"""Real PostgreSQL: an on_message trigger that found nothing is not read again until what it watches changes.

Opt in with BOOTSTRAP_TEST_DATABASE_URL. Each test drives the daemon's real scanner (due page, evaluator, enqueue)
over agents, sessions and messages; ``scan_starts`` counts the looks at the chat history.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from app.core.json_types import JsonObject
from app.dao.trigger_dao import agent_trigger_dao
from app.db.connection import DbConnection, Params, Row
from app.records.trigger import AgentTriggerRecord
from app.services import trigger_daemon
from app.services.trigger_runtime.dispatch import enqueue_due_trigger
from app.services.trigger_runtime.evaluator import evaluate_trigger
from app.services.trigger_runtime.scan import TriggerScanner
from message_trigger_fixtures import (
    CREATED,
    FIRST,
    NOW,
    bystander,
    named_agent,
    open_session,
    participant,
    post,
    queued,
    race,
    scan_starts,
    second_connection,
    seed_fires,
    tick,
    watch_messages,
    watch_world,
)
from test_openclaw_update_postgres import db

__all__ = ["db"]


def key(trigger_id: UUID, message_id: UUID) -> str:
    return f"on_message:{trigger_id}:{message_id}"


async def assert_wakes_once(
    db: DbConnection,
    monkeypatch: pytest.MonkeyPatch,
    expected_key: str,
    change: Callable[[], Awaitable[None]],
) -> None:
    """The trigger found nothing and sits idle; ``change`` makes it look again, find the message and queue it once."""
    scans = scan_starts(monkeypatch)
    await tick()
    await tick()
    assert len(scans) == 1
    assert not await queued(db)
    await change()
    await tick()
    await tick()
    assert len(scans) == 2
    assert [row["idempotency_key"] for row in await queued(db)] == [expected_key]


async def test_an_idle_trigger_reads_the_history_once_while_other_due_triggers_keep_moving(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an on_message trigger with nothing to find, and an unrelated interval trigger that is due
    watch = await watch_world(db)
    _ = await watch_messages(watch)
    interval = await agent_trigger_dao.create(
        obj_in={
            "agent_id": watch.watcher_id,
            "name": "tick",
            "type": "interval",
            "config": {"minutes": 1},
            "created_at": CREATED,
        }
    )
    scans = scan_starts(monkeypatch)
    # When the daemon ticks several times
    for _ in range(4):
        await tick()
    # Then the history was searched once, not per tick, and the interval trigger was still queued
    assert len(scans) == 1
    assert [row["trigger_id"] for row in await queued(db)] == [interval.id]


async def test_an_idle_watch_still_expires_and_settles_its_queued_match(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    trigger = await agent_trigger_dao.get(trigger_id)
    assert trigger is not None
    expiry = NOW + timedelta(minutes=1)
    _ = await agent_trigger_dao.update(db_obj=trigger, obj_in={"expires_at": expiry})
    _ = await post(db, watch, await open_session(db, watch))
    scans = scan_starts(monkeypatch)
    await tick()
    assert [row["status"] for row in await queued(db)] == ["pending"]

    await tick(now=expiry)

    expired = await agent_trigger_dao.get(trigger_id)
    assert expired is not None
    assert not expired.is_enabled
    assert [row["status"] for row in await queued(db)] == ["failed"]
    assert len(scans) == 1


async def test_traffic_the_trigger_does_not_watch_leaves_it_idle(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an idle trigger, another tenant's watcher, and a bystander agent in the same tenant
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    elsewhere = await watch_world(db)
    theirs = await watch_messages(elsewhere)
    bystander_participant = await bystander(db, watch)
    scans = scan_starts(monkeypatch)
    await tick()
    assert len(scans) == 2
    session = await open_session(db, watch)
    trigger_session = await open_session(db, watch, channel="trigger")
    # When the bystander speaks, the watched agent speaks in a trigger session or as a system note, and another
    # tenant's watched agent speaks
    _ = await post(db, watch, session, participant_id=bystander_participant)
    _ = await post(db, watch, trigger_session)
    _ = await post(db, watch, session, role="system")
    other_session = await open_session(db, elsewhere)
    _ = await post(db, elsewhere, other_session)
    await tick()
    # Then only the other tenant's watcher looked again
    assert len(scans) == 3
    assert [row["trigger_id"] for row in await queued(db)] == [theirs]
    # And the watched agent speaking in a conversation wakes this trigger and queues that message
    message = await post(db, watch, session)
    await tick()
    assert len(scans) == 4
    assert key(trigger_id, message) in [row["idempotency_key"] for row in await queued(db)]


async def test_a_message_that_commits_after_the_read_is_found_on_the_next_tick(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a message still in flight in another connection, older than the tick that will miss it
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    session = await open_session(db, watch)
    scans = scan_starts(monkeypatch)
    async with second_connection(db) as writer:
        message = await post(writer, watch, session)
        original = DbConnection.fetchone
        in_flight = [writer]

        async def commit_after_read(self: DbConnection, query: str, params: Params = None) -> Row | None:
            row = await original(self, query, params)
            if in_flight and "FROM chat_messages cm" in query:
                await in_flight.pop().commit()  # lands after the read looked, before the miss is recorded
            return row

        monkeypatch.setattr(DbConnection, "fetchone", commit_after_read)
        # When a tick reads while it is invisible and the writer commits before the miss is recorded
        await tick()
        assert not await queued(db)
    # Then the next tick looks again, finds it and queues it once; the one after reads nothing
    await tick()
    await tick()
    assert len(scans) == 2
    assert [row["idempotency_key"] for row in await queued(db)] == [key(trigger_id, message)]


async def test_two_workers_racing_to_queue_the_same_match_create_one_execution(db: DbConnection) -> None:
    # Given a matching message and two workers that both read the trigger as due
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    message = await post(db, watch, await open_session(db, watch))

    async def worker() -> bool:
        due = await agent_trigger_dao.list_due_page(now=NOW, after=None, limit=10)
        (mine,) = [d.trigger for d in due if d.trigger.id == trigger_id]
        assert await evaluate_trigger(mine, NOW)
        return await enqueue_due_trigger(mine, NOW, "UTC")

    # When both enqueue at the same moment
    results = await race(db, trigger_id, worker(), worker())
    # Then exactly one created the execution and the other found it queued
    assert sorted(results, key=bool) == [False, True]
    assert [row["idempotency_key"] for row in await queued(db)] == [key(trigger_id, message)]


async def test_a_match_waiting_to_start_is_not_read_again_across_ticks_and_a_restart(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a matching message that a tick queued
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    message = await post(db, watch, await open_session(db, watch))
    scans = scan_starts(monkeypatch)
    await tick()
    [execution] = await queued(db)
    assert execution["idempotency_key"] == key(trigger_id, message)
    # When more ticks pass and a restarted process, with no memory of the earlier ones, ticks too
    await tick()
    await tick()
    await tick(TriggerScanner())
    # Then nothing read the history again and nothing was queued twice
    assert len(scans) == 1
    assert len(await queued(db)) == 1
    # And once the execution starts the trigger reads from its new watch point, once, and queues nothing more
    execution_id = execution["id"]
    assert isinstance(execution_id, UUID)
    later = NOW + timedelta(minutes=5)
    await agent_trigger_dao.record_first_starts([execution_id], now=NOW + timedelta(minutes=1))
    await tick(now=later)
    await tick(now=later)
    assert len(scans) == 2
    assert len(await queued(db)) == 1


@pytest.mark.parametrize("failure", ["raises", "hangs"])
async def test_a_failed_or_timed_out_read_is_not_recorded_as_a_miss(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    # Given a matching message and a history read that fails or never returns before the deadline
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    message = await post(db, watch, await open_session(db, watch))
    monkeypatch.setattr(trigger_daemon, "EVALUATION_DEADLINE_SECONDS", 0.05)
    scans = scan_starts(monkeypatch)
    original = DbConnection.fetchone
    broken = [True]

    async def unreliable(self: DbConnection, query: str, params: Params = None) -> Row | None:
        if broken and "FROM chat_messages cm" in query:
            if failure == "raises":
                raise TimeoutError("statement timeout")
            await asyncio.Event().wait()
        return await original(self, query, params)

    monkeypatch.setattr(DbConnection, "fetchone", unreliable)
    # When the tick runs, and then the read recovers
    await tick()
    assert not await queued(db)
    broken.clear()
    await tick()
    # Then the failure did not hide the message: the next tick read again and queued it
    assert len(scans) == 2
    assert [row["idempotency_key"] for row in await queued(db)] == [key(trigger_id, message)]


async def test_an_enqueue_that_fails_leaves_the_trigger_eligible(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a matching message whose execution cannot be inserted on the first tick
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    message = await post(db, watch, await open_session(db, watch))
    scans = scan_starts(monkeypatch)
    original = DbConnection.fetchone
    refusing = [True]

    async def refuse_insert(self: DbConnection, query: str, params: Params = None) -> Row | None:
        if refusing and "INSERT INTO trigger_executions" in query:
            raise OSError("connection lost")
        return await original(self, query, params)

    monkeypatch.setattr(DbConnection, "fetchone", refuse_insert)
    await tick()
    assert not await queued(db)
    refusing.clear()
    # When the next tick runs
    await tick()
    await tick()
    # Then the failed enqueue recorded nothing: the trigger read again, queued the message, and is idle after
    assert len(scans) == 2
    assert [row["idempotency_key"] for row in await queued(db)] == [key(trigger_id, message)]


async def test_editing_the_watch_makes_the_trigger_look_again(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given another agent that already spoke, and a trigger watching an agent that did not
    watch = await watch_world(db)
    other, other_name = await named_agent(db, watch.tenant_id, watch.user_id, "Other")
    other_participant = await participant(db, other, other_name)
    message = await post(db, watch, await open_session(db, watch), participant_id=other_participant)
    trigger_id = await watch_messages(watch)

    async def edit() -> None:
        record = await agent_trigger_dao.get(trigger_id)
        assert record is not None
        _ = await agent_trigger_dao.update(db_obj=record, obj_in={"config": {"from_agent_name": other_name}})

    # When the watch is edited to name the other agent, then it finds that message
    await assert_wakes_once(db, monkeypatch, key(trigger_id, message), edit)


async def test_a_conversation_that_leaves_the_trigger_channel_wakes_the_watch(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the watched agent's message in a trigger-channel conversation, which never matches
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    session = await open_session(db, watch, channel="trigger")
    message = await post(db, watch, session)

    async def reclassify() -> None:
        await db.execute("UPDATE chat_sessions SET source_channel = 'web' WHERE id = %(id)s", {"id": session})

    # When the conversation is reclassified as a web one, then the message matches
    await assert_wakes_once(db, monkeypatch, key(trigger_id, message), reclassify)


async def test_a_session_title_that_starts_to_match_wakes_a_user_name_watch(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a watch on a person nobody is named after, and a user message in an unrelated conversation
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch, config={"from_user_name": "Pat Quinn"})
    session = await open_session(db, watch, agent_id=watch.watcher_id, title="General")
    message = await post(db, watch, session, role="user")

    async def retitle() -> None:
        await db.execute("UPDATE chat_sessions SET title = 'Pat Quinn sync' WHERE id = %(id)s", {"id": session})

    # When the conversation is retitled with that name, then its message matches
    await assert_wakes_once(db, monkeypatch, key(trigger_id, message), retitle)


async def test_a_user_who_starts_to_match_the_name_wakes_a_user_name_watch(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a watch on a person nobody is named after, and that conversation's user message
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch, config={"from_user_name": "Pat Quinn"})
    session = await open_session(db, watch, agent_id=watch.watcher_id, title="General")
    message = await post(db, watch, session, role="user")

    async def rename() -> None:
        await db.execute("UPDATE users SET display_name = 'Pat Quinn' WHERE id = %(id)s", {"id": watch.user_id})

    # When the user is renamed to that name, then the message is theirs
    await assert_wakes_once(db, monkeypatch, key(trigger_id, message), rename)


async def test_the_watch_follows_the_source_agent_as_it_appears_in_its_own_tenant_only(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a watch on a name no agent has yet, in a world where the watched agent will have no participant at first
    watch = await watch_world(db, with_participant=False)
    await db.execute("UPDATE agents SET name = 'Someone' WHERE id = %(id)s", {"id": watch.source_id})
    trigger_id = await watch_messages(watch)
    scans = scan_starts(monkeypatch)
    await tick()
    assert len(scans) == 1
    # When an agent with that name appears in another tenant, the trigger stays idle
    foreign = await watch_world(db)
    await db.execute(
        "UPDATE agents SET name = %(name)s WHERE id = %(id)s", {"name": watch.source_name, "id": foreign.source_id}
    )
    await tick()
    assert len(scans) == 1
    # And when one is named so in its own tenant, then given a participant, then a message, each change wakes it
    await db.execute(
        "UPDATE agents SET name = %(name)s WHERE id = %(id)s", {"name": watch.source_name, "id": watch.source_id}
    )
    await tick()
    assert len(scans) == 2
    _ = await participant(db, watch.source_id, watch.source_name, watch.participant_id)
    await tick()
    assert len(scans) == 3
    message = await post(db, watch, await open_session(db, watch))
    await tick()
    await tick()
    assert len(scans) == 4
    assert [row["idempotency_key"] for row in await queued(db)] == [key(trigger_id, message)]


async def test_the_hourly_limit_charges_only_new_executions(db: DbConnection) -> None:
    from app.dao.message_trigger_dao import FireLimitExceededError

    # Given an agent that already queued 28 on_message executions this hour
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    await seed_fires(db, trigger_id, watch.watcher_id, 28)
    stored = await agent_trigger_dao.get(trigger_id)
    assert stored is not None

    def matching(message_id: UUID) -> AgentTriggerRecord:
        config = {
            **stored.config,
            "_matched_message": "m",
            "_matched_message_id": str(message_id),
            "_matched_from": "s",
        }
        return replace(stored, config=config)

    first, second, third = uuid4(), uuid4(), uuid4()
    # When a new match, the same match again, another new match and one more are queued
    assert await enqueue_due_trigger(matching(first), NOW, "UTC") is True
    assert await enqueue_due_trigger(matching(first), NOW, "UTC") is False
    assert await enqueue_due_trigger(matching(second), NOW, "UTC") is True
    with pytest.raises(FireLimitExceededError):
        await enqueue_due_trigger(matching(third), NOW, "UTC")
    # Then the duplicate used no slot, the 30th fit, the 31st was refused and left no row
    assert len(await queued(db)) == 30
    assert key(trigger_id, third) not in [row["idempotency_key"] for row in await queued(db)]


async def test_two_matches_racing_for_the_last_hourly_slot_queue_one(db: DbConnection) -> None:
    from app.dao.message_trigger_dao import FireLimitExceededError

    # Given an agent with 29 executions this hour and two different matches ready to queue
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    await seed_fires(db, trigger_id, watch.watcher_id, 29)
    stored = await agent_trigger_dao.get(trigger_id)
    assert stored is not None

    async def enqueue(message_id: UUID) -> bool:
        config = {
            **stored.config,
            "_matched_message": "m",
            "_matched_message_id": str(message_id),
            "_matched_from": "s",
        }
        return await enqueue_due_trigger(replace(stored, config=config), NOW, "UTC")

    # When both enqueue at the same moment
    results = await race(db, trigger_id, enqueue(uuid4()), enqueue(uuid4()))
    # Then one took the last slot and the other was refused: the hour holds 30
    assert sorted(type(result).__name__ for result in results) == [FireLimitExceededError.__name__, "bool"]
    assert len(await queued(db)) == 30


@pytest.mark.parametrize("watched", ["agent", "user"])
async def test_a_side_question_and_its_answer_match_no_trigger(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch, watched: str
) -> None:
    # Given an ordinary message, then a newer side question with its answer
    watch = await watch_world(db)
    agent_id = watch.source_id if watched == "agent" else watch.watcher_id
    config: JsonObject | None = None if watched == "agent" else {"from_user_name": "Pat Quinn"}
    if watched == "user":
        await db.execute("UPDATE users SET display_name = 'Pat Quinn' WHERE id = %(id)s", {"id": watch.user_id})
    _ = await watch_messages(watch, config=config)
    session = await open_session(db, watch, agent_id=agent_id)
    asker = await participant(db, watch.watcher_id, "Asker")
    ordinary = await post(db, watch, session, role="assistant" if watched == "agent" else "user")
    question = await post(
        db, watch, session, role="user", content="/btw why?", at=FIRST + timedelta(minutes=1), participant_id=asker
    )
    answer = await post(db, watch, session, at=FIRST + timedelta(minutes=2))
    await db.execute(
        "INSERT INTO chat_side_questions (id, agent_id, user_id, session_id, reply_session_id, message_id, answer_id, "
        "question, expires_at, finished_at) VALUES (%(question)s, %(agent)s, %(user)s, %(session)s, %(session)s, "
        "%(question)s, %(answer)s, 'why?', now(), now())",
        {"question": question, "answer": answer, "agent": agent_id, "user": watch.user_id, "session": session},
    )
    # When the daemon looks
    await tick()
    # Then the ordinary message is the newest one it sees
    assert [str(row["idempotency_key"]).rsplit(":", 1)[-1] for row in await queued(db)] == [str(ordinary)]
