"""Real PostgreSQL: a watch's observation never expires with time, and cleaning the change journal hides no change.

Opt in with BOOTSTRAP_TEST_DATABASE_URL. Each test drives the daemon's real scanner over agents, sessions and
messages; ``scan_starts`` counts the looks at the chat history and ``clean_journal`` is one journal cleanup.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from app.db.connection import DbConnection, Params, Row
from message_trigger_fixtures import (
    FIRST,
    NOW,
    bystander,
    clean_journal,
    let_older_transactions_finish,
    open_session,
    post,
    queued,
    scan_starts,
    second_connection,
    tick,
    watch_messages,
    watch_world,
)
from test_openclaw_update_postgres import db

__all__ = ["db"]


def key(trigger_id: UUID, message_id: UUID) -> str:
    return f"on_message:{trigger_id}:{message_id}"


async def test_an_idle_watch_is_not_read_again_however_many_hours_pass(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a watch that looked once and found nothing
    watch = await watch_world(db)
    _ = await watch_messages(watch)
    scans = scan_starts(monkeypatch)
    await tick()
    # When the daemon keeps ticking for days and nothing it watches has changed
    for hours in (1, 2, 6, 24, 72):
        await tick(now=NOW + timedelta(hours=hours))
    # Then it is still idle: only a change, never the passing of time, makes it look again
    assert len(scans) == 1


async def test_cleanup_leaves_an_idle_watch_idle_and_wakes_the_one_whose_change_it_removed(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two watches in different tenants, both idle after a miss
    watch, other = await watch_world(db), await watch_world(db)
    _ = await watch_messages(watch)
    theirs = await watch_messages(other)
    noise = await bystander(db, watch)
    await let_older_transactions_finish(db)
    scans = scan_starts(monkeypatch)
    await tick()
    assert len(scans) == 2
    # When the other tenant's watched agent speaks and a bystander is busy, and the journal is cleaned before any
    # tick has looked
    message = await post(db, other, await open_session(db, other))
    session = await open_session(db, watch)
    for _ in range(5):
        _ = await post(db, watch, session, participant_id=noise)
    await let_older_transactions_finish(db)
    assert await clean_journal() >= 6
    assert await db.fetchval("SELECT count(*) FROM trigger_scan_changes") == 0
    await tick()
    await tick()
    # Then only the watch whose change was cleaned looks again, and finds the message
    assert len(scans) == 3
    assert [row["idempotency_key"] for row in await queued(db)] == [key(theirs, message)]


async def test_a_writer_that_stays_open_through_cleanups_is_found_when_it_commits(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a message written in a transaction that stays open, and a watch that looked while it was open
    watch = await watch_world(db)
    noise = await bystander(db, watch)
    trigger_id = await watch_messages(watch)
    session, noise_session = await open_session(db, watch), await open_session(db, watch)
    await let_older_transactions_finish(db)
    scans = scan_starts(monkeypatch)
    async with second_connection(db) as writer:
        message = await post(writer, watch, session)
        writer_id = await writer.fetchval("SELECT pg_current_xact_id()::text")
        await tick()
        assert len(scans) == 1
        # When unrelated traffic and several cleanups pass while it stays open
        for _ in range(3):
            _ = await post(db, watch, noise_session, participant_id=noise)
            _ = await clean_journal()
        await tick()
        # Then nothing newer than the open writer was cleaned away, and the watch stays idle
        newer = "SELECT count(*) FROM trigger_scan_changes WHERE txid > %(writer)s::xid8"
        assert await db.fetchval(newer, {"writer": writer_id}) == 3
        assert len(scans) == 1
        await writer.commit()
    # And when it commits and the journal is cleaned again, the watch looks again and finds the message
    await let_older_transactions_finish(db)
    assert await clean_journal() >= 1
    await tick()
    await tick()
    assert len(scans) == 2
    assert [row["idempotency_key"] for row in await queued(db)] == [key(trigger_id, message)]


async def test_a_user_message_written_before_its_session_is_visible_wakes_the_inbox_after_cleanup(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch, config={"from_user_name": "rendezvous"})
    message = uuid4()
    scans = scan_starts(monkeypatch)
    async with second_connection(db) as creator, second_connection(db) as writer:
        session = await open_session(creator, watch, agent_id=watch.watcher_id)
        # A conversation id is text, not a foreign key. The message can be written without seeing the new session.
        await writer.execute(
            "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id, created_at) "
            "VALUES (%(id)s, %(agent)s, %(user)s, 'user', 'rendezvous', %(session)s, %(at)s)",
            {"id": message, "agent": watch.watcher_id, "user": watch.user_id, "session": str(session), "at": FIRST},
        )
        await creator.commit()
        await tick()
        assert not await queued(db)
        await writer.commit()

    await let_older_transactions_finish(db)
    _ = await clean_journal()
    await tick()
    await tick()
    assert [row["idempotency_key"] for row in await queued(db)] == [key(trigger_id, message)]
    assert len(scans) == 2


async def test_a_look_that_began_before_a_cleanup_is_not_trusted_after_it(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a message in flight when a look begins, and a look whose read ends before the writer commits
    watch = await watch_world(db)
    trigger_id = await watch_messages(watch)
    session = await open_session(db, watch)
    await let_older_transactions_finish(db)
    scans = scan_starts(monkeypatch)
    async with second_connection(db) as writer:
        message = await post(writer, watch, session)
        original = DbConnection.fetchone
        in_flight = [writer]

        async def commit_and_clean_after_read(self: DbConnection, query: str, params: Params = None) -> Row | None:
            row = await original(self, query, params)
            if in_flight and "FROM chat_messages cm" in query:
                await in_flight.pop().commit()
                await let_older_transactions_finish(db)
                _ = await clean_journal()  # the journal forgets the commit before the miss is recorded
            return row

        monkeypatch.setattr(DbConnection, "fetchone", commit_and_clean_after_read)
        # When the miss is recorded after the commit and the cleanup
        await tick()
    # Then the observation is not trusted: the next tick looks again, finds the message and queues it once
    await tick()
    await tick()
    assert len(scans) == 2
    assert [row["idempotency_key"] for row in await queued(db)] == [key(trigger_id, message)]
