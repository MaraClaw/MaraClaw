"""Real PostgreSQL: one DingTalk native event key has exactly one owner, whichever message type reaches it first.

A media message is only recorded as an intake when the stream acknowledges it; its receipt comes when the worker accepts
it. Until then a text delivery under the same key must be refused, and a media message must be refused once a text turn
holds the key. Overlapping deliveries queue on the key, so the later one always meets the earlier one's commit, and the
channel authority an admission checked stays locked until its row has committed.
"""

import asyncio

import anyio
import pytest
from tests.channel_submission_fixtures import channel_db, receipt_db
from tests.dingtalk_intake_fixtures import DingTalkWorld, accepted_file, dingtalk_world

__all__ = ["channel_db", "dingtalk_world", "receipt_db"]

from app.api.dingtalk import process_dingtalk_message
from app.core.json_types import int_from_row
from app.db.errors import LockNotAvailableError
from app.db.session import transaction
from app.services.channels import dingtalk_intake, submissions

ADVISORY_WAITERS = (
    "SELECT count(*) AS waiters FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)
LOCK_CHANNEL = "SELECT id FROM channel_configs WHERE id = %(id)s FOR UPDATE NOWAIT"
EXPIRE = "UPDATE dingtalk_media_intakes SET expires_at = now() - interval '1 second'"
# What each message type writes first, and the DAO call that writes it.
OWNER_ROW = {
    "media": (dingtalk_intake.dingtalk_intake_dao, "record"),
    "text": (submissions.channel_event_receipt_dao, "reserve"),
}


async def media(world: DingTalkWorld) -> None:
    """The stream's media path before it acknowledges."""
    await world.admit(await world.file())


async def text(world: DingTalkWorld) -> None:
    """The stream's text path: acceptance under the same native key as ``media``."""
    delivery = await world.delivery("text", "native-1", {}, text="other")
    await process_dingtalk_message(native=delivery.event, user_text=delivery.event.text)


OPERATIONS = {"media": media, "text": text}


def park_after_owner_row(monkeypatch: pytest.MonkeyPatch, first: str) -> tuple[asyncio.Event, asyncio.Event]:
    """Park the first delivery right after it wrote its owner row, then let it go when ``release`` is set."""
    owned, release = asyncio.Event(), asyncio.Event()
    target, name = OWNER_ROW[first]
    write = getattr(target, name)

    async def written(row):
        outcome = await write(row)
        owned.set()
        await release.wait()
        return outcome

    monkeypatch.setattr(target, name, written)
    return owned, release


async def queued_or_done(world: DingTalkWorld, rival: asyncio.Task[None]) -> None:
    """Return once ``rival`` waits behind another session's advisory lock, or ended without having to wait."""
    with anyio.fail_after(10):
        while not rival.done() and int_from_row((await world.committed(ADVISORY_WAITERS))[0]["waiters"]) == 0:
            await anyio.lowlevel.checkpoint()


async def lock_channel(world: DingTalkWorld) -> None:
    """Take the channel row as an authority change does, without waiting for it."""
    db = world.fixture.db.second
    async with transaction(db):
        await db.execute(LOCK_CHANNEL, {"id": world.config_id})


async def test_text_cannot_take_the_key_of_a_pending_media_message(dingtalk_world: DingTalkWorld):
    # Given: a media message the stream acknowledged, still waiting for its worker
    world = dingtalk_world
    await media(world)
    # When: a text delivery carries the same native ID
    with pytest.raises(submissions.ChannelEventConflictError):
        await text(world)
    # Then: it left no receipt or turn behind, and the worker still finishes the media message exactly once
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}
    assert (await world.intake())["phase"] == "pending"
    await dingtalk_intake.run_pass()
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}
    (stored,) = await world.uploads()
    assert await world.transcript() == accepted_file(stored, "report.docx")


async def test_media_cannot_take_the_key_of_an_accepted_text_message(dingtalk_world: DingTalkWorld):
    # Given: a text message whose turn the chat accepted
    world = dingtalk_world
    await text(world)
    # When: a media message arrives under the same native ID
    with pytest.raises(submissions.ChannelEventConflictError):
        await media(world)
    # Then: no intake was recorded and nothing was fetched
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 0}
    assert world.host.requests == []


async def test_an_expired_media_intake_still_owns_its_key(dingtalk_world: DingTalkWorld):
    # Given: a media message that expired before any worker reached it
    world = dingtalk_world
    await media(world)
    await world.change(EXPIRE)
    await dingtalk_intake.run_pass()
    assert (await world.intake())["phase"] == "expired"
    # When: a text delivery carries the same native ID
    with pytest.raises(submissions.ChannelEventConflictError):
        await text(world)
    # Then: the key stays with the settled intake, as a receipt would keep it
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}
    assert world.host.requests == []


@pytest.mark.parametrize(
    ("first", "second", "owned_rows"),
    [
        ("media", "text", {"receipts": 0, "messages": 0, "intakes": 1}),
        ("text", "media", {"receipts": 1, "messages": 1, "intakes": 0}),
    ],
)
async def test_overlapping_deliveries_of_one_key_leave_the_first_as_owner_and_refuse_the_other(
    dingtalk_world: DingTalkWorld, monkeypatch: pytest.MonkeyPatch, first: str, second: str, owned_rows: dict[str, int]
):
    # Given: the first delivery has written its owner row and is parked inside its transaction
    world = dingtalk_world
    owned, release = park_after_owner_row(monkeypatch, first)

    async def rival_after_owner() -> None:
        await owned.wait()
        await OPERATIONS[second](world)

    owner, rival = asyncio.create_task(OPERATIONS[first](world)), asyncio.create_task(rival_after_owner())
    # When: the other delivery starts and meets that transaction at the key (or, with no lock, finishes alone)
    try:
        await queued_or_done(world, rival)
    finally:
        release.set()
    outcomes = await asyncio.gather(owner, rival, return_exceptions=True)
    # Then: the first delivery owns the key alone and the other is refused
    assert outcomes[0] is None
    assert isinstance(outcomes[1], submissions.ChannelEventConflictError)
    assert await world.counts() == owned_rows


async def test_the_channel_stays_locked_until_the_media_admission_commits(
    dingtalk_world: DingTalkWorld, monkeypatch: pytest.MonkeyPatch
):
    # Given: an admission parked after it recorded the intake, before its commit
    world = dingtalk_world
    owned, release = park_after_owner_row(monkeypatch, "media")
    admission = asyncio.create_task(media(world))
    try:
        with anyio.fail_after(10):
            await owned.wait()
        # When / Then: no authority change can take the channel row the admission checked
        with pytest.raises(LockNotAvailableError):
            await lock_channel(world)
    finally:
        release.set()
    await admission
    # And: the row is free again once the admission has committed
    await lock_channel(world)
