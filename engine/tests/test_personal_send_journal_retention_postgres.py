"""Real PostgreSQL: the personal send journals still answer a replayed command and an echo after a retention pass.

A journal row is what makes a gateway report that retries a chunk (the command id is fixed per delivery) find its
send already done, and what recognizes the account's own echo by message id. Each test finishes a send through the
real journal, ages it to just inside the gateway report lifetime, runs one real worker pass at the shortest window
the settings accept, and replays the command: it must find its row, send nothing a second time and still be dropped as
an echo. A send older than the window is purged by the same pass, which shows the pass ran and what the window guards.
"""

from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import HTTPException
from tests.channel_submission_fixtures import ChannelDatabase, channel_db, receipt_db
from tests.personal_expiry_fixtures import ATTEMPT_LIMIT, Lane, lane
from tests.test_whatsapp_personal_integration import (
    connected as whatsapp_connected,
    message_for as whatsapp_message_for,
    target_for as whatsapp_target_for,
)
from tests.test_zalo_media_plan import stored_file
from tests.zalo_personal_fixtures import bind, connected as zalo_connected, route_for

from app.config import MIN_PERSONAL_SEND_RETENTION_DAYS, get_settings
from app.dao.whatsapp_personal_dao import reaped as whatsapp_reaped, revoke as whatsapp_revoke
from app.db.session import transaction
from app.records.outbound_plan import OutboundChunk, OutboundFileChunk
from app.records.zalo_personal import ZaloConnection, ZaloSource
from app.services import gateway_report_relay as relay, operational_log_retention_worker as worker
from app.services.channels.whatsapp_personal_events import handle_frame
from app.services.channels.whatsapp_personal_intake import accept_message
from app.services.channels.whatsapp_personal_journal import (
    PersonalSendPendingError,
    authorize_dispatch as whatsapp_authorize_dispatch,
    enqueue as whatsapp_enqueue,
)
from app.services.channels.whatsapp_personal_protocol import SendResult
from app.services.channels.zalo_personal_journal import (
    authorize_dispatch as zalo_authorize_dispatch,
    enqueue as zalo_enqueue,
    record_result,
)
from app.services.channels.zalo_personal_media_journal import authorize_media_dispatch, pending_media
from app.services.channels.zalo_personal_source import authorize_zalo_source

__all__ = ["channel_db", "lane", "receipt_db"]

# Hours before now at which the replayed send finished: one hour inside the gateway report lifetime.
INSIDE_LIFETIME_HOURS = get_settings().GATEWAY_REPORT_MAX_AGE_HOURS - 1
OUTSIDE_WINDOW_HOURS = (MIN_PERSONAL_SEND_RETENTION_DAYS + 23) * 24
FINISHED_AT = {
    "whatsapp_personal_sends": (
        "UPDATE whatsapp_personal_sends SET finished_at = now() - make_interval(hours => %(hours)s) "
        "WHERE command_id = %(id)s"
    ),
    "zalo_personal_sends": (
        "UPDATE zalo_personal_sends SET finished_at = now() - make_interval(hours => %(hours)s) WHERE command_id = %(id)s"
    ),
    "zalo_personal_media_sends": (
        "UPDATE zalo_personal_media_sends SET finished_at = now() - make_interval(hours => %(hours)s) "
        "WHERE command_id = %(id)s"
    ),
}
COMMANDS = {
    "whatsapp_personal_sends": "SELECT command_id FROM whatsapp_personal_sends",
    "zalo_personal_sends": "SELECT command_id FROM zalo_personal_sends",
    "zalo_personal_media_sends": "SELECT command_id FROM zalo_personal_media_sends",
}


class PassFinishedError(Exception):
    pass


async def age(f: ChannelDatabase, table: str, command_id: UUID, hours: int) -> None:
    await f.db.first.execute(FINISHED_AT[table], {"id": command_id, "hours": hours})


async def retention_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """One real worker pass on the open transaction, with each journal at the shortest window the settings accept."""
    assert MIN_PERSONAL_SEND_RETENTION_DAYS * 24 > get_settings().GATEWAY_REPORT_MAX_AGE_HOURS

    async def finish_pass(seconds: float) -> None:
        raise PassFinishedError

    monkeypatch.setattr(worker, "sleep", finish_pass)
    for setting in (
        "WHATSAPP_PERSONAL_SEND_RETENTION_DAYS",
        "ZALO_PERSONAL_SEND_RETENTION_DAYS",
        "ZALO_PERSONAL_MEDIA_SEND_RETENTION_DAYS",
    ):
        monkeypatch.setattr(get_settings(), setting, MIN_PERSONAL_SEND_RETENTION_DAYS)
    with pytest.raises(PassFinishedError):
        await worker.start_operational_log_retention_worker()


async def commands(f: ChannelDatabase, table: str) -> set[UUID]:
    rows = await f.db.first.fetchall(COMMANDS[table])
    return {row["command_id"] for row in rows if isinstance(row["command_id"], UUID)}


async def finish_whatsapp_send(f: ChannelDatabase, owner, chunk: OutboundChunk) -> str:
    with pytest.raises(PersonalSendPendingError):
        await whatsapp_enqueue(whatsapp_target_for(owner), chunk)
    command = await whatsapp_authorize_dispatch(owner)
    assert command is not None
    frame = SendResult(
        type="send_result",
        id="ack",
        token="test",
        command_id=str(command.command_id),
        message_id=command.message_id,
        outcome="accepted",
    )
    await handle_frame(owner, frame)
    return command.message_id


async def finish_zalo_send(owned: ZaloConnection, destination: str, chunk: OutboundChunk, native_id: str) -> None:
    with pytest.raises(PersonalSendPendingError):
        await zalo_enqueue(destination, chunk)
    assert await zalo_authorize_dispatch(owned) is not None
    await record_result(owned, chunk.key, "accepted", native_id)


async def test_whatsapp_replay_and_echo_survive_a_retention_pass(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a send that finished inside the gateway report lifetime, and another that finished past the window.
    f = channel_db
    replayed, forgotten = OutboundChunk(text="assistant", key=uuid4()), OutboundChunk(text="old", key=uuid4())
    async with transaction(f.db.first):
        owner = await whatsapp_connected(f)
        echo_id = await finish_whatsapp_send(f, owner, replayed)
        await age(f, "whatsapp_personal_sends", replayed.key, INSIDE_LIFETIME_HOURS)
        _ = await finish_whatsapp_send(f, owner, forgotten)
        await age(f, "whatsapp_personal_sends", forgotten.key, OUTSIDE_WINDOW_HOURS)
        # When one retention pass runs and the gateway report replays the command.
        await retention_pass(monkeypatch)
        await whatsapp_enqueue(whatsapp_target_for(owner), replayed)
        # Then the journal still holds the replayed command as accepted, so nothing is dispatched a second time, and
        # the echo of its message id is dropped; the older send is gone, and replaying it would queue a new send.
        assert await commands(f, "whatsapp_personal_sends") == {replayed.key}
        assert await whatsapp_authorize_dispatch(owner) is None
        with pytest.raises(HTTPException):
            await accept_message(owner, whatsapp_message_for(owner, echo_id))
        with pytest.raises(PersonalSendPendingError):
            await whatsapp_enqueue(whatsapp_target_for(owner), forgotten)


async def test_zalo_replay_and_echo_survive_a_retention_pass(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a text send that finished inside the gateway report lifetime, and another that finished past the window.
    f = channel_db
    replayed, forgotten = OutboundChunk(text="reply", key=uuid4()), OutboundChunk(text="old", key=uuid4())
    async with transaction(f.db.first):
        owned = await zalo_connected(f)
        await bind(f, owned)
        destination = route_for(owned).external_id()
        await finish_zalo_send(owned, destination, replayed, "echo-1")
        await age(f, "zalo_personal_sends", replayed.key, INSIDE_LIFETIME_HOURS)
        await finish_zalo_send(owned, destination, forgotten, "echo-2")
        await age(f, "zalo_personal_sends", forgotten.key, OUTSIDE_WINDOW_HOURS)
        # When one retention pass runs and the gateway report replays the command.
        await retention_pass(monkeypatch)
        await zalo_enqueue(destination, replayed)
        # Then the replay finds its accepted row and dispatches nothing, and intake still drops the echo by message id;
        # the older send is gone, and replaying it would queue a new send.
        assert await commands(f, "zalo_personal_sends") == {replayed.key}
        assert await zalo_authorize_dispatch(owned) is None
        assert owned.claim_token is not None
        assert owned.account_id is not None
        echo = ZaloSource(
            owned.config_id, owned.auth_epoch, owned.generation, owned.claim_token, owned.account_id, "echo-1"
        )
        with pytest.raises(HTTPException, match="echo"):
            await authorize_zalo_source(echo, owned.agent_id)
        with pytest.raises(PersonalSendPendingError):
            await zalo_enqueue(destination, forgotten)


async def test_zalo_media_replay_survives_a_retention_pass(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a media send that finished inside the gateway report lifetime, and another that finished past the window.
    f = channel_db
    replayed, forgotten = (
        OutboundFileChunk(key=uuid4(), file=stored_file()),
        OutboundFileChunk(key=uuid4(), file=stored_file()),
    )
    async with transaction(f.db.first):
        owned = await zalo_connected(f)
        await bind(f, owned)
        destination = route_for(owned).external_id()
        for chunk, native_id, hours in (
            (replayed, "media-1", INSIDE_LIFETIME_HOURS),
            (forgotten, "media-2", OUTSIDE_WINDOW_HOURS),
        ):
            with pytest.raises(PersonalSendPendingError):
                await zalo_enqueue(destination, chunk)
            assert await pending_media(owned) is not None
            assert await authorize_media_dispatch(owned, chunk.key) is not None
            await record_result(owned, chunk.key, "accepted", native_id)
            await age(f, "zalo_personal_media_sends", chunk.key, hours)
        # When one retention pass runs and the gateway report replays the command.
        await retention_pass(monkeypatch)
        await zalo_enqueue(destination, replayed)
        # Then the replay finds its accepted row and stages nothing; the older send is gone.
        assert await commands(f, "zalo_personal_media_sends") == {replayed.key}
        assert await pending_media(owned) is None
        with pytest.raises(PersonalSendPendingError):
            await zalo_enqueue(destination, forgotten)


async def test_whatsapp_revoke_and_reap_stamp_finished_at_so_their_sends_can_be_purged(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a dispatched send, a pending one behind it, and a connection that is then reaped and revoked.
    f = channel_db
    dispatched, waiting = OutboundChunk(text="in flight", key=uuid4()), OutboundChunk(text="waiting", key=uuid4())
    async with transaction(f.db.first):
        owner = await whatsapp_connected(f)
        with pytest.raises(PersonalSendPendingError):
            await whatsapp_enqueue(whatsapp_target_for(owner), dispatched)
        assert await whatsapp_authorize_dispatch(owner) is not None
        with pytest.raises(PersonalSendPendingError):
            await whatsapp_enqueue(whatsapp_target_for(owner), waiting)
        assert await whatsapp_reaped(owner)
        await whatsapp_revoke(owner.agent_id, purge=False)
        # Then both rows ended terminal with a finished_at stamp, which is what makes a send eligible for retention.
        rows = await f.db.first.fetchall(
            "SELECT state, finished_at IS NOT NULL AS finished FROM whatsapp_personal_sends"
        )
        assert sorted((row["state"], row["finished"]) for row in rows) == [("cancelled", True), ("uncertain", True)]
        # And a pass past the window purges them both.
        for command_id in await commands(f, "whatsapp_personal_sends"):
            await age(f, "whatsapp_personal_sends", command_id, OUTSIDE_WINDOW_HOURS)
        await retention_pass(monkeypatch)
        assert await commands(f, "whatsapp_personal_sends") == set()


@pytest.mark.parametrize(
    ("outcome", "reason", "delivered", "state"),
    [
        ("queued", "attempts_exhausted", False, "cancelled"),
        ("uncertain", "dispatch_unconfirmed", False, "uncertain"),
        ("accepted", None, True, "accepted"),
    ],
)
async def test_the_report_keeps_its_outcome_after_the_purge_of_its_journal_rows(
    lane: Lane,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Literal["queued", "uncertain", "accepted"],
    reason: str | None,
    delivered: bool,
    state: str,
) -> None:
    # Given a report at its attempt limit whose queued send the bridge left alone, lost track of, or confirmed
    command_id = await lane.queue()
    if outcome != "queued":
        sent = await lane.dispatch()
        assert sent is not None
        await lane.answer(sent, outcome)
    await lane.wear(attempts=ATTEMPT_LIMIT)
    assert await lane.relay() == 1
    assert await lane.journal() == {command_id: state}
    assert await lane.finished() == {command_id}
    # When a retention pass purges the finished send past its window
    await lane.age_journal(OUTSIDE_WINDOW_HOURS)
    await retention_pass(monkeypatch)
    assert await lane.journal() == {}
    # Then the report still tells cancellation, unconfirmed dispatch and acceptance apart, and a restart repeats nothing
    settled = await lane.report()
    assert (settled.terminal_reason, settled.delivered_at is not None) == (reason, delivered)
    assert await lane.relay() == 0
    assert await lane.dispatch() is None
    assert await lane.journal() == {}


async def test_a_stale_enqueue_cannot_revive_an_expired_send_even_after_its_row_was_purged(
    lane: Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a worker that leased the report and stopped just before it enqueues the chunk
    real_send = relay.send_chunk
    entered, resume, enqueued = anyio.Event(), anyio.Event(), list[UUID]()

    async def pausing_send(outbound, chunk, **kwargs):
        enqueued.append(chunk.key)
        if len(enqueued) == 1:
            entered.set()
            await resume.wait()
        return await real_send(outbound, chunk, **kwargs)

    monkeypatch.setattr(relay, "send_chunk", pausing_send)
    with anyio.fail_after(60):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(lane.relay)
            await entered.wait()
            # When its lease runs out, a second worker queues the chunk, the report expires and the send is purged
            lane.clock.now += timedelta(seconds=120)
            assert await lane.relay() == 1
            assert list((await lane.journal()).values()) == ["pending"]
            due = (await lane.report()).available_at
            assert due is not None
            assert due > lane.clock.now
            assert await lane.relay() == 0
            lane.clock.now = due
            await lane.wear(attempts=ATTEMPT_LIMIT)
            assert await lane.relay() == 1
            assert (await lane.report()).terminal_reason == "attempts_exhausted"
            await lane.age_journal(OUTSIDE_WINDOW_HOURS)
            await retention_pass(monkeypatch)
            assert await lane.journal() == {}
            # And the stale worker resumes its enqueue
            resume.set()
    # Then the enqueue is refused: nothing is queued, so no reconnect can send the retired reply
    assert await lane.journal() == {}
    assert await lane.dispatch() is None
    assert (await lane.report()).terminal_reason == "attempts_exhausted"
