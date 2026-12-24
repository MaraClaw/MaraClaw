"""The lock step of a board write, with fakes: what is locked, in what order, and before what.

A board write takes the organization, the people it attaches and the agents it mentions before the board row, which is
its first write: a transfer holds a person's row and then asks for board rows, so a board writer must never hold the
board row and then ask for that person.
"""

from datetime import UTC, datetime
from typing import Final
from unittest.mock import ANY, AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.core.domain.boards import MAX_MENTIONS_PER_TEXT, BoardAccess, BoardTicketPriority, BoardTicketType
from app.dao.board_dao import board_column_dao, board_dao, board_member_dao
from app.dao.board_placement import PlaceAt, Placement, PlacementQuery
from app.db.connection import DbConnection
from app.db.errors import UniqueViolationError
from app.records.board import BoardTicketRecord
from app.services import board_writes
from app.services.board_access import BoardCaller
from app.services.board_mentions import lock_mention_targets
from app.services.board_writes import (
    INVALID_AFTER_TICKET_CODE,
    POSITION_ATTEMPTS,
    POSITION_INDEX,
    LockedBoard,
    Slot,
    judge_place,
    lock_for_write,
    make_slot,
    retry_position_conflicts,
    sits_in_place,
)
from board_mentions_fixtures import Mentions, mentions, world

__all__ = ["mentions", "world"]

FIRST_VERSION = 7


def db() -> AsyncMock:
    return AsyncMock(spec=DbConnection)


def refusal() -> HTTPException:
    return HTTPException(422, "refused")


def locks(*user_ids: UUID) -> list[str]:
    return ["lock:tenant:shared", *(f"lock:user:{user_id}:shared" for user_id in sorted(user_ids))]


@pytest.fixture
async def writes(mentions: Mentions, monkeypatch: pytest.MonkeyPatch) -> Mentions:
    """The mention world with the board row and the writer's own row on it noted in the same event list."""
    version = FIRST_VERSION - 1
    real_get = board_member_dao.get

    async def bump(board_id: UUID, tenant_id: UUID) -> int | None:
        nonlocal version
        mentions.events.append("bump")
        version += 1
        return version

    async def member(board_id: UUID, user_id: UUID):
        mentions.events.append("member")
        return await real_get(board_id, user_id)

    monkeypatch.setattr(board_dao, "bump_version", bump)
    monkeypatch.setattr(board_member_dao, "get", member)
    return mentions


def caller(s: Mentions, who: str) -> BoardCaller:
    return BoardCaller(user=s.world.people[who], tenant=s.world.acme)


async def test_the_lock_step_locks_the_organization_then_every_person_in_ascending_order_then_the_agents(
    mentions: Mentions,
):
    # Given a write that mentions two people and an agent and attaches its writer.
    agent = mentions.add_agent()
    writer = mentions.world.people["ba"]
    refs = [mentions.ref("oa"), mentions.ref("bm"), agent]

    # When the lock step runs.
    await lock_mention_targets(db(), mentions.world.acme_id, refs, attached={writer.id: None})

    # Then the writer is locked among the mentioned people, by id, and the agent comes last.
    people = [writer.id, mentions.world.people["oa"].id, mentions.world.people["bm"].id]
    assert mentions.events == [*locks(*people), f"lock:agent:{agent.id}"]


async def test_a_person_attached_to_a_write_is_locked_with_nobody_else_to_lock(mentions: Mentions):
    # Given a write that mentions nobody but attaches an assignee.
    assignee = mentions.world.people["plain"]

    # When the lock step runs.
    await lock_mention_targets(db(), mentions.world.acme_id, [], attached={assignee.id: refusal()})

    # Then the organization and that person are locked, shared.
    assert mentions.events == locks(assignee.id)


async def test_a_write_that_names_nobody_takes_no_lock_at_all(mentions: Mentions):
    # When the lock step runs for no refs and no attached person.
    await lock_mention_targets(db(), mentions.world.acme_id, [])
    await lock_mention_targets(db(), mentions.world.acme_id, [], attached={})

    # Then nothing is locked.
    assert mentions.events == []


async def test_more_distinct_refs_than_a_text_may_hold_is_the_typed_422_before_any_lock(mentions: Mentions):
    # Given more members than a text may mention.
    members = [mentions.user_ref(mentions.add_person()) for _ in range(MAX_MENTIONS_PER_TEXT + 1)]

    # When the lock step runs for all of them.
    with pytest.raises(HTTPException) as refused:
        await lock_mention_targets(db(), mentions.world.acme_id, members)

    # Then it is the typed refusal and nothing was locked.
    assert refused.value.status_code == 422
    assert refused.value.detail == {"code": "too_many_mentions", "message": ANY, "limit": MAX_MENTIONS_PER_TEXT}
    assert mentions.events == []


async def test_a_person_who_cannot_be_locked_is_refused_as_what_they_were_named_as(mentions: Mentions):
    stranger = mentions.world.people["foreign_oa"]
    acme = mentions.world.acme_id

    # A mentioned person of another company is the typed mention refusal.
    with pytest.raises(HTTPException) as as_mention:
        await lock_mention_targets(db(), acme, [mentions.user_ref(stranger)])
    assert as_mention.value.detail == {"code": "invalid_mention", "message": ANY}

    # An attached person of another company is the refusal the write named for them.
    named = refusal()
    with pytest.raises(HTTPException) as as_attached:
        await lock_mention_targets(db(), acme, [], attached={stranger.id: named})
    assert as_attached.value is named

    # An attached person with no refusal of their own gets the lock helper's own error, as does a missing writer.
    with pytest.raises(HTTPException) as moved:
        await lock_mention_targets(db(), acme, [], attached={stranger.id: None})
    assert moved.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        await lock_mention_targets(db(), acme, [], attached={uuid4(): None})
    assert missing.value.status_code == 404

    # A person who is both mentioned and attached is refused as mentioned.
    with pytest.raises(HTTPException) as both:
        await lock_mention_targets(db(), acme, [mentions.user_ref(stranger)], attached={stranger.id: named})
    assert both.value is not named
    assert both.value.status_code == 422

    # An agent of another company is the mention refusal too.
    foreign_agent = mentions.add_agent(tenant=mentions.world.other_id)
    with pytest.raises(HTTPException) as agent:
        await lock_mention_targets(db(), acme, [foreign_agent])
    assert agent.value.status_code == 422


async def test_a_write_that_names_people_locks_them_all_before_it_bumps_the_board_row(writes: Mentions):
    # Given a board admin who attaches an assignee and mentions two people.
    assignee = writes.world.people["plain"]
    ba = writes.world.people["ba"]
    refs = [writes.ref("oa"), writes.ref("bm")]

    # When the write takes its locks.
    locked = await lock_for_write(
        db(), caller(writes, "ba"), writes.board, attached={ba.id: None, assignee.id: refusal()}, refs=refs
    )

    # Then every person is locked first, by id, then the board row is bumped, then the writer's own row is read.
    people = [ba.id, assignee.id, writes.world.people["oa"].id, writes.world.people["bm"].id]
    assert writes.events == [*locks(*people), "bump", "member"]
    assert locked == LockedBoard(version=FIRST_VERSION, access=BoardAccess.BOARD_ADMIN)


async def test_a_write_that_names_nobody_bumps_the_board_row_without_any_organization_or_person_lock(writes: Mentions):
    # When a board member's write names nobody.
    locked = await lock_for_write(db(), caller(writes, "bm"), writes.board)

    # Then the board row is the first and only lock, and the writer's access is read under it.
    assert writes.events == ["bump", "member"]
    assert locked == LockedBoard(version=FIRST_VERSION, access=BoardAccess.BOARD_MEMBER)


async def test_an_organization_admin_who_has_no_row_on_the_board_still_settles_as_one(writes: Mentions):
    locked = await lock_for_write(db(), caller(writes, "oa"), writes.board)

    assert locked.access is BoardAccess.ORG_ADMIN
    assert writes.events == ["bump"]


async def test_a_writer_who_lost_the_board_since_the_request_began_gets_the_404_under_the_lock(writes: Mentions):
    # Given a member who was taken off the board after the request read their row.
    del writes.world.records.members[(writes.world.roadmap, writes.world.people["bm"].id)]

    # When their write takes its locks.
    with pytest.raises(HTTPException) as refused:
        _ = await lock_for_write(db(), caller(writes, "bm"), writes.board)

    # Then it is the 404 of someone who does not reach the board, judged after the bump.
    assert refused.value.status_code == 404
    assert writes.events == ["bump", "member"]


async def test_a_board_that_is_gone_is_the_404(writes: Mentions, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(board_dao, "bump_version", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as refused:
        _ = await lock_for_write(db(), caller(writes, "oa"), writes.board)

    assert refused.value.status_code == 404
    assert writes.events == []


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits a write makes between two tries, recorded instead of slept."""
    seen: list[float] = []

    async def record(seconds: float) -> None:
        seen.append(seconds)

    monkeypatch.setattr(board_writes, "sleep", record)
    return seen


async def test_a_write_that_found_its_key_taken_is_tried_again_after_a_growing_wait(waits: list[float]):
    # Given a write that loses its key twice and then gets one.
    tries = 0

    async def attempt() -> str:
        nonlocal tries
        tries += 1
        if tries <= 2:
            raise UniqueViolationError(constraint=POSITION_INDEX)
        return "placed"

    # When it runs.
    result = await retry_position_conflicts(attempt, jitter=lambda: 1.0)

    # Then it was tried three times, waiting a little longer after each clash.
    assert (result, tries) == ("placed", 3)
    assert len(waits) == 2
    assert 0 < waits[0] < waits[1]


async def test_the_last_try_that_clashes_is_the_typed_409_and_another_unique_violation_is_not_tried_again(
    waits: list[float],
):
    # Given a write that never gets its key.
    tries = 0

    async def always_taken() -> str:
        nonlocal tries
        tries += 1
        raise UniqueViolationError(constraint=POSITION_INDEX)

    # When it runs, it is tried the allowed number of times and then refused.
    with pytest.raises(HTTPException) as refused:
        _ = await retry_position_conflicts(always_taken)
    assert refused.value.status_code == 409
    assert refused.value.detail == {"code": "position_conflict", "message": ANY}
    assert (tries, len(waits)) == (POSITION_ATTEMPTS, POSITION_ATTEMPTS - 1)

    # And a clash on any other constraint goes through at once, with no wait.
    async def other_constraint() -> str:
        raise UniqueViolationError(constraint="ux_board_columns_board_name")

    with pytest.raises(UniqueViolationError):
        _ = await retry_position_conflicts(other_constraint)
    assert len(waits) == POSITION_ATTEMPTS - 1


NO_COLUMN_CODE: Final = "the_code_of_the_caller"
LONG_KEY: Final = "a0" + "z" * 30
"""A key of 32 characters, the longest allowed: the key between it and ``a1`` has 33, which asks for a renumbering."""
KEYS: Final = ["a0", "a1", "a2", "a3"]


def place(at: PlaceAt, anchor: UUID | None = None, moving: UUID | None = None) -> PlacementQuery:
    return PlacementQuery(board_id=uuid4(), column_id=uuid4(), at=at, anchor_id=anchor, moving_id=moving)


def ticket_at(column_id: UUID, position: str) -> BoardTicketRecord:
    now = datetime.now(UTC)
    return BoardTicketRecord(
        id=uuid4(),
        tenant_id=uuid4(),
        board_id=uuid4(),
        column_id=column_id,
        number=1,
        type=BoardTicketType.TASK,
        priority=BoardTicketPriority.MEDIUM,
        title="Fix the login",
        description="",
        position=position,
        version=1,
        author_id=None,
        author_name="Ana",
        assignee_id=None,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.parametrize(
    ("near", "at", "code"),
    [
        (Placement(False, False, None, None), PlaceAt.TOP, NO_COLUMN_CODE),
        (Placement(False, True, "a0", None), PlaceAt.AFTER, NO_COLUMN_CODE),
        (Placement(True, False, "a0", None), PlaceAt.AFTER, INVALID_AFTER_TICKET_CODE),
    ],
    ids=["no column", "no column and an anchor", "no anchor"],
)
def test_a_place_in_a_column_that_is_not_the_boards_or_after_a_ticket_that_is_not_its_is_a_typed_422(
    near: Placement, at: PlaceAt, code: str
):
    # When the place is judged against what the database found.
    with pytest.raises(HTTPException) as refused:
        judge_place(near, place(at, anchor=uuid4()), NO_COLUMN_CODE)

    # Then it is the 422 that names what is wrong, the column first, with the code the caller chose for the column.
    assert refused.value.status_code == 422
    assert refused.value.detail == {"code": code, "message": ANY}


@pytest.mark.parametrize(
    ("near", "at"),
    [
        (Placement(True, False, None, "a0"), PlaceAt.TOP),
        (Placement(True, False, "a0", None), PlaceAt.BOTTOM),
        (Placement(True, True, "a0", "a1"), PlaceAt.AFTER),
    ],
    ids=["top needs no anchor", "bottom needs no anchor", "after an anchor of the column"],
)
def test_a_place_in_a_column_of_the_board_is_let_through_when_it_needs_nothing_else(near: Placement, at: PlaceAt):
    judge_place(near, place(at, anchor=uuid4()), NO_COLUMN_CODE)


@pytest.mark.parametrize(
    ("lower", "upper", "position", "sits"),
    [
        ("a0", "a2", "a1", True),
        ("a0", "a2", "a0", False),
        ("a0", "a2", "a2", False),
        ("a1", "a2", "a0", False),
        ("a0", "a1", "a2", False),
        (None, "a1", "a0", True),
        (None, "a1", "a1", False),
        (None, "a1", "a2", False),
        ("a1", None, "a2", True),
        ("a1", None, "a1", False),
        ("a1", None, "a0", False),
        (None, None, "a1", True),
    ],
)
def test_a_ticket_sits_in_a_place_only_strictly_between_the_keys_around_it(
    lower: str | None, upper: str | None, position: str, sits: bool
):
    column = uuid4()

    assert sits_in_place(ticket_at(column, position), column, Placement(True, True, lower, upper)) is sits


def test_a_ticket_of_another_column_never_sits_in_the_place():
    assert sits_in_place(ticket_at(uuid4(), "a1"), uuid4(), Placement(True, True, None, None)) is False


@pytest.fixture
def column_ids(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The tickets of the column in the order the column holds them, read only when a column is renumbered."""
    reader = AsyncMock(return_value=[])
    monkeypatch.setattr(board_column_dao, "ticket_ids", reader)
    return reader


@pytest.fixture
def no_room(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every key made counts as too long, so each place asks for the column to be renumbered."""

    def too_long(_key: str) -> bool:
        return True

    monkeypatch.setattr(board_writes, "needs_rebalance", too_long)


async def test_a_key_that_fits_is_the_whole_slot_and_the_column_is_never_read(column_ids: AsyncMock):
    # When the slot between two short keys is made.
    slot = await make_slot(place(PlaceAt.AFTER, anchor=uuid4()), Placement(True, True, "a0", "a1"))

    # Then it is one key strictly between them, nothing is renumbered and the column was not read.
    assert "a0" < slot.key < "a1"
    assert slot.renumbered == ()
    column_ids.assert_not_awaited()


async def test_a_place_between_keys_with_no_room_renumbers_the_column_in_order_around_a_free_key(
    column_ids: AsyncMock,
):
    # Given a column of three tickets whose first two keys have no key between them, and a ticket going after the first.
    first, second, third = uuid4(), uuid4(), uuid4()
    column_ids.return_value = [first, second, third]

    # When the slot is made.
    slot = await make_slot(place(PlaceAt.AFTER, anchor=first), Placement(True, True, LONG_KEY, "a1"))

    # Then the three keep their order on new keys and the one in between is left free, right after the first.
    assert slot == Slot("a1", ((first, "a0"), (second, "a2"), (third, "a3")))
    column_ids.assert_awaited_once()


@pytest.mark.usefixtures("no_room")
@pytest.mark.parametrize(
    ("at", "anchor_index", "free"),
    [(PlaceAt.TOP, None, 0), (PlaceAt.AFTER, 1, 2), (PlaceAt.BOTTOM, None, 3)],
    ids=["top", "after the second", "bottom"],
)
async def test_the_free_key_of_a_renumbered_column_is_at_the_top_after_the_anchor_or_at_the_bottom(
    column_ids: AsyncMock, at: PlaceAt, anchor_index: int | None, free: int
):
    # Given a column of three tickets and a place with no room.
    tickets = [uuid4(), uuid4(), uuid4()]
    column_ids.return_value = tickets
    anchor = None if anchor_index is None else tickets[anchor_index]

    # When the slot is made.
    slot = await make_slot(place(at, anchor=anchor), Placement(True, True, "a0", "a1"))

    # Then the free key is the one at the place and the tickets take the others in their order.
    assert slot.key == KEYS[free]
    assert [ticket for ticket, _ in slot.renumbered] == tickets
    assert [key for _, key in slot.renumbered] == [key for index, key in enumerate(KEYS) if index != free]


@pytest.mark.usefixtures("no_room")
async def test_the_ticket_being_moved_is_left_out_of_the_neighbors_and_takes_the_free_key_itself(
    column_ids: AsyncMock,
):
    # Given a column whose middle ticket goes to the bottom, where there is no room for its key.
    first, mover, last = uuid4(), uuid4(), uuid4()
    column_ids.return_value = [first, mover, last]

    # When the slot is made.
    slot = await make_slot(place(PlaceAt.AFTER, anchor=last, moving=mover), Placement(True, True, "a2", None))

    # Then the others are renumbered around the free key and the mover is given it in the same list.
    assert slot == Slot("a2", ((first, "a0"), (last, "a1"), (mover, "a2")))


@pytest.mark.usefixtures("no_room")
async def test_a_ticket_coming_from_another_column_is_not_renumbered_with_this_one(column_ids: AsyncMock):
    # Given a column of two tickets and a ticket of another column that goes to its bottom.
    first, last, outsider = uuid4(), uuid4(), uuid4()
    column_ids.return_value = [first, last]

    # When the slot is made.
    slot = await make_slot(place(PlaceAt.AFTER, anchor=last, moving=outsider), Placement(True, True, "a1", None))

    # Then only the two that are there are renumbered, and the outsider only learns the free key.
    assert slot == Slot("a2", ((first, "a0"), (last, "a1")))
