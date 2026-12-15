from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import anyio

from app.dao.okr_outreach_dao import okr_outreach_dao as outreach
from app.records.okr_outreach import (
    ClaimPolicy,
    EffectStep,
    InflightEffect,
    OutreachEffects,
    OutreachKind,
    OutreachState,
    OutreachSubject,
    OutreachTargetRecord,
    RecordedKeyResult,
    Settlement,
)
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from okr_outreach_fixtures import (
    PERIOD_END,
    PERIOD_START,
    OkrWorld,
    agent_subjects,
    count,
    database_now,
    member_subjects,
    okr_world,
    run_for,
    tracked_agent,
    tracked_member,
)

__all__ = ["broadcast_db"]

POLICY = ClaimPolicy(lease_seconds=60, batch_size=5, max_attempts=3)
LAPSE = timedelta(seconds=POLICY.lease_seconds + 1)


async def _claims(now: datetime) -> AsyncIterator[list[OutreachTargetRecord]]:
    while batch := await outreach.claim(POLICY, now=now):
        yield batch


async def queued_members(db: PersistenceDB, world: OkrWorld, size: int) -> list[OutreachSubject]:
    return member_subjects(*[await tracked_member(db, world, f"Person {index}") for index in range(size)])


async def test_accept_keeps_the_run_identity_and_one_typed_pending_target_per_subject(broadcast_db: PersistenceDB):
    # Given an OKR agent tracking a person and a digital employee.
    world = await okr_world(broadcast_db)
    bob, helper = await tracked_member(broadcast_db, world), await tracked_agent(broadcast_db, world)

    # When the administrator's request is accepted.
    queued = await outreach.accept(run_for(world), [*member_subjects(bob), *agent_subjects(helper)])

    # Then the run keeps who asked, for which agent and period, and each subject has one pending typed target.
    assert queued == 2
    assert await broadcast_db.admin.fetchall(
        "SELECT tenant_id, agent_id, initiated_by, period_start, period_end FROM okr_outreach_runs"
    ) == [
        {
            "tenant_id": world.tenant_id,
            "agent_id": world.agent_id,
            "initiated_by": world.initiator.id,
            "period_start": PERIOD_START,
            "period_end": PERIOD_END,
        }
    ]
    assert await broadcast_db.admin.fetchall(
        "SELECT kind, member_id, subject_agent_id, state, attempts, effects FROM okr_outreach_targets ORDER BY kind"
    ) == [
        {
            "kind": "agent",
            "member_id": None,
            "subject_agent_id": helper,
            "state": "pending",
            "attempts": 0,
            "effects": {},
        },
        {
            "kind": "member",
            "member_id": bob,
            "subject_agent_id": None,
            "state": "pending",
            "attempts": 0,
            "effects": {},
        },
    ]


async def test_a_repeated_request_queues_nothing_and_leaves_no_empty_run(broadcast_db: PersistenceDB):
    # Given subjects that are already pending.
    world = await okr_world(broadcast_db)
    subjects = await queued_members(broadcast_db, world, 3)
    assert await outreach.accept(run_for(world), subjects) == 3

    # When the same audience is requested again.
    queued = await outreach.accept(run_for(world), subjects)

    # Then no competing target or empty run appeared.
    assert queued == 0
    assert (await count(broadcast_db, "okr_outreach_runs"), await count(broadcast_db, "okr_outreach_targets")) == (1, 3)


async def test_concurrent_requests_queue_each_subject_once(broadcast_db: PersistenceDB):
    # Given eight clicks on the same six people at once.
    world = await okr_world(broadcast_db)
    subjects = await queued_members(broadcast_db, world, 6)
    queued: list[int] = []

    async def click() -> None:
        queued.append(await outreach.accept(run_for(world), subjects))

    # When they are accepted together.
    async with anyio.create_task_group() as clicks:
        for _ in range(8):
            clicks.start_soon(click)

    # Then every person has one target, and only the clicks that queued something kept a run.
    assert sum(queued) == 6
    assert await count(broadcast_db, "okr_outreach_targets") == 6
    assert await count(broadcast_db, "okr_outreach_runs") == sum(1 for number in queued if number)


async def test_overlapping_requests_queue_only_the_new_subjects(broadcast_db: PersistenceDB):
    # Given a second audience that shares one person with the first.
    world = await okr_world(broadcast_db)
    first, shared, last = await queued_members(broadcast_db, world, 3)

    # When both are accepted.
    queued = [
        await outreach.accept(run_for(world), [first, shared]),
        await outreach.accept(run_for(world), [shared, last]),
    ]

    # Then the shared person was queued once.
    assert queued == [2, 1]
    assert await count(broadcast_db, "okr_outreach_targets") == 3


async def test_a_subject_whose_target_finished_can_be_queued_again(broadcast_db: PersistenceDB):
    # Given a person whose earlier target is done.
    world = await okr_world(broadcast_db)
    (person,) = await queued_members(broadcast_db, world, 1)
    _ = await outreach.accept(run_for(world), [person])
    now = await database_now(broadcast_db)
    (claim,) = await outreach.claim(POLICY, now=now)
    assert await outreach.settle(claim, Settlement(OutreachState.DONE), now=now)

    # When the next request names them again.
    queued = await outreach.accept(run_for(world), [person])

    # Then a new pending target joins the finished one.
    assert queued == 1
    assert await broadcast_db.admin.fetchall("SELECT state FROM okr_outreach_targets ORDER BY created_at") == [
        {"state": "done"},
        {"state": "pending"},
    ]


async def test_claims_are_bounded_batches_of_one_agent_and_period(broadcast_db: PersistenceDB):
    # Given twelve people of one agent and two of another.
    world, other = await okr_world(broadcast_db), await okr_world(broadcast_db)
    _ = await outreach.accept(run_for(world), await queued_members(broadcast_db, world, 12))
    _ = await outreach.accept(run_for(other), await queued_members(broadcast_db, other, 2))
    now = await database_now(broadcast_db) + timedelta(seconds=1)

    # When a worker claims until nothing is due.
    batches = [batch async for batch in _claims(now)]

    # Then no batch exceeds the bound or mixes agents, and each target was claimed once, running under one token.
    assert sorted(len(batch) for batch in batches) == [2, 2, 5, 5]
    for batch in batches:
        assert len({(target.agent_id, target.period_start) for target in batch}) == 1
        assert len({target.claim_token for target in batch}) == 1
        assert {(target.state, target.attempts) for target in batch} == {(OutreachState.RUNNING, 1)}
        assert all(target.lease_expires_at == now + timedelta(seconds=POLICY.lease_seconds) for target in batch)


async def test_concurrent_claims_never_share_a_target(broadcast_db: PersistenceDB):
    # Given twelve due targets and four workers.
    world = await okr_world(broadcast_db)
    _ = await outreach.accept(run_for(world), await queued_members(broadcast_db, world, 12))
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    taken: list[list[UUID]] = []

    async def worker() -> None:
        taken.append([target.id async for batch in _claims(now) for target in batch])

    # When they claim at once.
    async with anyio.create_task_group() as workers:
        for _ in range(4):
            workers.start_soon(worker)

    # Then every target went to exactly one worker.
    claimed = [target for worker_claims in taken for target in worker_claims]
    assert len(claimed) == len(set(claimed)) == 12


async def test_a_lapsed_lease_is_reclaimed_and_the_previous_holder_is_fenced(broadcast_db: PersistenceDB):
    # Given a claimed target whose worker went silent past its lease.
    world = await okr_world(broadcast_db)
    (person,) = await queued_members(broadcast_db, world, 1)
    _ = await outreach.accept(run_for(world), [person])
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    (stale,) = await outreach.claim(POLICY, now=now)

    # When another worker reclaims it.
    (current,) = await outreach.claim(POLICY, now=now + LAPSE)

    # Then the old holder can neither record an effect nor settle, and the new one can.
    assert (current.id, current.attempts) == (stale.id, 2)
    assert current.claim_token != stale.claim_token
    sent = OutreachEffects(messaged=True)
    assert not await outreach.save_effects(stale, sent, now=now + LAPSE)
    assert not await outreach.settle(stale, Settlement(OutreachState.DONE), now=now + LAPSE)
    assert await outreach.save_effects(current, sent, now=now + LAPSE)
    assert await outreach.settle(current, Settlement(OutreachState.DONE), now=now + LAPSE)
    assert await broadcast_db.admin.fetchall("SELECT state, effects FROM okr_outreach_targets") == [
        {
            "state": "done",
            "effects": {"messaged": True, "reply": "", "objective_id": None, "key_results": [], "inflight": None},
        }
    ]


async def test_an_effect_cannot_start_after_the_lease_lapsed_but_a_confirmed_one_is_still_recorded(
    broadcast_db: PersistenceDB,
):
    # Given a claim that has not been reclaimed yet but whose lease is over.
    world = await okr_world(broadcast_db)
    _ = await outreach.accept(run_for(world), await queued_members(broadcast_db, world, 1))
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    (claim,) = await outreach.claim(POLICY, now=now)
    sending = OutreachEffects(inflight=InflightEffect(EffectStep.MESSAGE))

    # When it tries to start a send after the lease and, earlier, did start one in time.
    late = await outreach.begin_effect(claim, sending, now=now + LAPSE)
    in_time = await outreach.begin_effect(claim, sending, now=now)

    # Then only the in-time start was allowed, and its confirmation is kept even after the lease.
    assert (late, in_time) == (False, True)
    assert await outreach.save_effects(claim, OutreachEffects(messaged=True), now=now + LAPSE)


async def test_effects_round_trip_as_typed_values(broadcast_db: PersistenceDB):
    # Given effects naming an objective, a recorded key result and an unconfirmed one.
    world = await okr_world(broadcast_db)
    _ = await outreach.accept(run_for(world), await queued_members(broadcast_db, world, 1))
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    (claim,) = await outreach.claim(POLICY, now=now)
    effects = OutreachEffects(
        messaged=True,
        objective_id=uuid4(),
        key_results=(RecordedKeyResult(uuid4(), "KR one"),),
        inflight=InflightEffect(EffectStep.KEY_RESULT, "KR two"),
        expected_key_results=("KR one", "KR two"),
    )

    # When they are saved and the record is read back.
    assert await outreach.save_effects(claim, effects, now=now)
    stored = await outreach.get(claim.id)

    # Then they come back equal, with the target's kind typed.
    assert stored is not None
    assert (stored.effects, stored.kind) == (effects, OutreachKind.MEMBER)


async def test_targets_out_of_attempts_fail_with_their_effects_instead_of_running_again(broadcast_db: PersistenceDB):
    # Given a target whose workers keep dying: three claims, each lapsing.
    world = await okr_world(broadcast_db)
    _ = await outreach.accept(run_for(world), await queued_members(broadcast_db, world, 1))
    moment = await database_now(broadcast_db) + timedelta(seconds=1)
    claims: list[OutreachTargetRecord] = []
    for _attempt in range(POLICY.max_attempts):
        claims += await outreach.claim(POLICY, now=moment)
        moment += LAPSE
    claim = claims[-1]
    assert await outreach.save_effects(claim, OutreachEffects(inflight=InflightEffect(EffectStep.MESSAGE)), now=moment)

    # When the next pass runs.
    failed = await outreach.fail_exhausted(POLICY, now=moment)
    taken = await outreach.claim(POLICY, now=moment)

    # Then the target failed for good, with its in-flight marker kept, and nothing was claimed.
    assert [(target.state, target.detail, target.effects.inflight) for target in failed] == [
        (OutreachState.FAILED, "attempt_limit", InflightEffect(EffectStep.MESSAGE))
    ]
    assert taken == []


async def test_release_hands_unfinished_targets_back_with_their_effects_and_attempts_refunded(
    broadcast_db: PersistenceDB,
):
    # Given two claimed targets, one of which already recorded a confirmed send.
    world = await okr_world(broadcast_db)
    _ = await outreach.accept(run_for(world), await queued_members(broadcast_db, world, 2))
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    first, second = await outreach.claim(POLICY, now=now)
    assert await outreach.save_effects(first, OutreachEffects(messaged=True), now=now)

    # When the worker is stopped and releases the batch.
    await outreach.release([first, second], now=now)

    # Then both are pending again with the first one's effects, and the interrupted attempt is not counted.
    rows = await broadcast_db.admin.fetchall(
        "SELECT state, attempts, claim_token, lease_expires_at, effects->>'messaged' AS messaged "
        "FROM okr_outreach_targets ORDER BY messaged NULLS LAST"
    )
    assert rows == [
        {"state": "pending", "attempts": 0, "claim_token": None, "lease_expires_at": None, "messaged": "true"},
        {"state": "pending", "attempts": 0, "claim_token": None, "lease_expires_at": None, "messaged": None},
    ]
    assert len(await outreach.claim(POLICY, now=now)) == 2


async def test_a_deferred_target_waits_for_its_time(broadcast_db: PersistenceDB):
    # Given a claimed target that is sent back to wait.
    world = await okr_world(broadcast_db)
    _ = await outreach.accept(run_for(world), await queued_members(broadcast_db, world, 1))
    now = await database_now(broadcast_db) + timedelta(seconds=1)
    (claim,) = await outreach.claim(POLICY, now=now)
    later = now + timedelta(minutes=5)
    assert await outreach.settle(claim, Settlement(OutreachState.PENDING, "model_failed", later), now=now)

    # When workers look before and at that time.
    early, due = await outreach.claim(POLICY, now=now), await outreach.claim(POLICY, now=later)

    # Then it is claimed only once due, on its second attempt, with its reason kept.
    assert early == []
    assert [(target.attempts, target.detail) for target in due] == [(2, "model_failed")]
