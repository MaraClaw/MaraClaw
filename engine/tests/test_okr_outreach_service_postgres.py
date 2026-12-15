from datetime import timedelta

import pytest

from app.dao.notification_dao import notification_dao
from app.dao.okr_outreach_dao import okr_outreach_dao as outreach
from app.records.okr_outreach import OutreachSubject
from app.services.okr_outreach import OUTREACH_TOOLS, POLICY, process_batch
from app.services.oneshot_contract import OneshotStatus
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db, member
from okr_outreach_fixtures import (
    OkrWorld,
    database_now,
    member_subjects,
    objective,
    okr_world,
    run_for,
    tracked_member,
)
from okr_outreach_service_fixtures import (
    Call,
    ScriptedModel,
    count_statements,
    external_person,
    platform_person,
    remind,
)

__all__ = ["broadcast_db"]


async def enqueue(world: OkrWorld, subjects: list[OutreachSubject]) -> None:
    assert await outreach.accept(run_for(world), subjects) == len(subjects)


async def states(db: PersistenceDB) -> dict[str, str]:
    rows = await db.admin.fetchall(
        "SELECT COALESCE(m.name, a.name) AS name, t.state FROM okr_outreach_targets AS t "
        "LEFT JOIN org_members AS m ON m.id = t.member_id LEFT JOIN agents AS a ON a.id = t.subject_agent_id"
    )
    return {str(row["name"]): str(row["state"]) for row in rows}


async def notice_body(world: OkrWorld) -> str | None:
    notice = await notification_dao.latest_system_task_failed(user_id=world.initiator.id, ref_id=world.agent_id)
    return None if notice is None else notice.body


async def test_a_batch_reminds_each_person_once_and_reports_who_could_not_be_reached(broadcast_db: PersistenceDB):
    # Given a person on an external channel, one on the platform and one nobody can reach.
    world = await okr_world(broadcast_db)
    boris = await external_person(broadcast_db, world, "Boris")
    brenda = await platform_person(broadcast_db, world, "Brenda")
    cyrano = await tracked_member(broadcast_db, world, "Cyrano")
    await enqueue(world, member_subjects(boris, brenda, cyrano))
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    model = ScriptedModel(
        (remind("Boris"), Call("send_platform_message", {"username": "Brenda", "message": "Please set your OKRs"}))
    )

    # When the batch is processed.
    await process_batch(await outreach.claim(POLICY, now=now), model.deps(now))

    # Then each reachable person was reminded once through their own channel in one model run, with the tools and
    # the round budget of two people, and the unreachable one failed with a notice for the administrator.
    assert [tool for tool, _ in model.executed] == ["send_channel_message", "send_platform_message"]
    (task,) = model.tasks
    assert (task.tool_names, task.max_rounds) == (OUTREACH_TOOLS, 7)
    assert "Cyrano" not in task.prompt
    assert await states(broadcast_db) == {"Boris": "done", "Brenda": "done", "Cyrano": "failed"}
    body = await notice_body(world)
    assert body is not None
    assert "Cyrano" in body
    assert len(body) <= 500


async def test_a_member_who_sets_an_objective_before_their_turn_is_skipped_not_nudged(broadcast_db: PersistenceDB):
    # Given two accepted people, one of whom sets an objective before the batch starts.
    world = await okr_world(broadcast_db)
    anouk_user = await member(broadcast_db, world.tenant_id)
    anouk = await tracked_member(broadcast_db, world, "Anouk", user_id=anouk_user.id, open_id="ou_Anouk")
    boris = await external_person(broadcast_db, world, "Boris")
    await enqueue(world, member_subjects(anouk, boris))
    _ = await objective(broadcast_db, world, anouk_user.id)
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    model = ScriptedModel((remind("Anouk"), remind("Boris")))

    # When the batch is processed.
    await process_batch(await outreach.claim(POLICY, now=now), model.deps(now))

    # Then Anouk was skipped and never contacted, and Boris was reminded.
    assert await states(broadcast_db) == {"Anouk": "skipped", "Boris": "done"}
    assert (model.sent_to("Anouk"), model.sent_to("Boris")) == (0, 1)
    assert "Anouk" not in model.tasks[0].prompt


async def test_a_person_no_longer_tracked_is_skipped_without_a_model_run(broadcast_db: PersistenceDB):
    # Given an accepted person whose relationship with the OKR agent ended before their turn.
    world = await okr_world(broadcast_db)
    boris = await external_person(broadcast_db, world, "Boris")
    await enqueue(world, member_subjects(boris))
    await broadcast_db.admin.execute("DELETE FROM agent_relationships WHERE member_id = %(id)s", {"id": boris})
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    model = ScriptedModel((remind("Boris"),))

    # When the batch is processed.
    await process_batch(await outreach.claim(POLICY, now=now), model.deps(now))

    # Then they were skipped and the model never ran.
    assert await states(broadcast_db) == {"Boris": "skipped"}
    assert model.tasks == []


async def test_eligibility_changes_while_an_earlier_target_is_contacted(broadcast_db: PersistenceDB):
    world = await okr_world(broadcast_db)
    first, second, third, last = [
        await external_person(broadcast_db, world, name) for name in ("First", "Second", "Third", "Last")
    ]
    await enqueue(world, member_subjects(first, second, third, last))

    async def during_first_send() -> str:
        _ = await objective(broadcast_db, world, second)
        await broadcast_db.admin.execute("DELETE FROM agent_relationships WHERE member_id = %s", (third,))
        return "✅ Delivered"

    model = ScriptedModel(
        (
            Call("send_channel_message", remind("First").arguments, during_first_send),
            remind("Second"),
            remind("Third"),
            remind("Last"),
        )
    )
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    await process_batch(await outreach.claim(POLICY, now=now), model.deps(now))
    assert [arguments["member_name"] for _, arguments in model.executed] == ["First", "Last"]
    assert await states(broadcast_db) == {"First": "done", "Second": "skipped", "Third": "skipped", "Last": "done"}


async def test_a_failing_model_run_defers_the_target_and_fails_it_once_attempts_are_spent(broadcast_db: PersistenceDB):
    # Given a person and a model run that keeps failing.
    world = await okr_world(broadcast_db)
    await enqueue(world, member_subjects(await external_person(broadcast_db, world, "Boris")))
    model = ScriptedModel((), status=OneshotStatus.FAILED)
    start = await database_now(broadcast_db) + timedelta(seconds=1)

    # When passes run, each as soon as the target is due again.
    await process_batch(await outreach.claim(POLICY, now=start), model.deps(start))
    too_early = await outreach.claim(POLICY, now=start + timedelta(seconds=10))
    second = start + timedelta(seconds=31)
    await process_batch(await outreach.claim(POLICY, now=second), model.deps(second))
    third = second + timedelta(seconds=121)
    await process_batch(await outreach.claim(POLICY, now=third), model.deps(third))

    # Then it waited between attempts, and after the last it failed for good with the administrator told.
    assert too_early == []
    assert len(model.tasks) == POLICY.max_attempts
    assert (await states(broadcast_db))["Boris"] == "failed"
    assert "Boris" in (await notice_body(world) or "")


async def test_a_failure_notice_stays_until_that_failure_is_resolved_and_other_successes_do_not_clear_it(
    broadcast_db: PersistenceDB,
):
    # Given a failed outreach to Cyrano and the notice for it.
    world = await okr_world(broadcast_db)
    cyrano = await tracked_member(broadcast_db, world, "Cyrano")
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    await enqueue(world, member_subjects(cyrano))
    await process_batch(await outreach.claim(POLICY, now=now), ScriptedModel(()).deps(now))
    assert "Cyrano" in (await notice_body(world) or "")

    # When another person is reminded, and later Cyrano sets an objective and one more person is reminded.
    boris = await external_person(broadcast_db, world, "Boris")
    await enqueue(world, member_subjects(boris))
    later = now + timedelta(minutes=1)
    await process_batch(await outreach.claim(POLICY, now=later), ScriptedModel((remind("Boris"),)).deps(later))
    still_open = await notice_body(world)
    _ = await objective(broadcast_db, world, cyrano)
    dora = await external_person(broadcast_db, world, "Dora")
    await enqueue(world, member_subjects(dora))
    final = later + timedelta(minutes=1)
    await process_batch(await outreach.claim(POLICY, now=final), ScriptedModel((remind("Dora"),)).deps(final))

    # Then the notice survived the unrelated success and went only once Cyrano's failure was resolved.
    assert "Cyrano" in (still_open or "")
    assert await notice_body(world) is None


async def test_the_statements_a_batch_costs_do_not_grow_with_the_off_batch_roster(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
):
    # Given the same batch of five platform people, once with two more people waiting and once with thirty-five.
    seen = count_statements(monkeypatch)
    costs: list[int] = []
    for waiting in (2, 35):
        await broadcast_db.admin.execute("DELETE FROM okr_outreach_runs")
        world = await okr_world(broadcast_db)
        names = [f"Boris{index}" for index in range(5)]
        first = [await platform_person(broadcast_db, world, name) for name in names]
        await enqueue(world, member_subjects(*first))
        queue = [await external_person(broadcast_db, world, f"Wait{index}") for index in range(waiting)]
        await enqueue(world, member_subjects(*queue))
        now = await database_now(broadcast_db) + timedelta(seconds=1)
        model = ScriptedModel(
            tuple(Call("send_platform_message", {"username": name, "message": "hi"}) for name in names)
        )

        # When that batch is claimed and processed.
        seen.clear()
        claims = await outreach.claim(POLICY, now=now)
        await process_batch(claims, model.deps(now))
        costs.append(len(seen))

        # Then it was the five first people, all reminded.
        assert {claim.subject_id for claim in claims} == set(first)
        assert len(model.executed) == 5

    # And the roster behind them added no statement.
    assert costs[0] == costs[1]
