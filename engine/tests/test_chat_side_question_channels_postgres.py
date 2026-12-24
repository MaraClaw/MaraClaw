"""A side question typed in a provider chat is consumed by ``accept_channel_event`` and answered through the relay."""

from collections.abc import Coroutine
from uuid import UUID

import pytest
from tests.channel_submission_fixtures import channel_db, receipt_db
from tests.test_chat_goal_channels_postgres import (
    _NOTHING,
    Seat,
    TelegramChat,
    World,
    _delivered_once,
    _select,
    _tally,
    seat,
    telegram_chat,
    world,
)

from app.db.session import get_connection, transaction
from app.records.agent import AgentRecord
from app.services import chat_side_question as side, gateway_report_relay as relay
from app.services.openclaw_gateway_rpc import SideAnswer

__all__ = ["channel_db", "receipt_db", "seat", "telegram_chat", "world"]


class Guest:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.work: list[Coroutine[object, object, None]] = []

    async def ask(self, _agent: AgentRecord, _id: UUID, key: str, question: str, _seconds: int) -> SideAnswer:
        self.asked.append((key, question))
        return SideAnswer("Main.py.", None)

    def schedule(self, work: Coroutine[object, object, None], _description: str) -> None:
        assert get_connection() is not None
        self.work.append(work)

    async def run(self) -> None:
        due, self.work = self.work, []
        for item in due:
            await item


@pytest.fixture
def guest(world: World, monkeypatch: pytest.MonkeyPatch):
    state = Guest()
    monkeypatch.setattr(side, "ask_side_question", state.ask)
    monkeypatch.setattr(side, "schedule_background_task", state.schedule)
    yield state
    for item in state.work:
        item.close()


async def _first_turn(world: World, seat: Seat) -> str:
    """Say one ordinary message and claim its turn as a guest would; return the guest session of the chat."""
    await seat.say(1, f"{seat.prefix}hello")
    async with transaction(world.fixture.db.first):
        (row,) = await world.fixture.db.first.fetchall(
            "SELECT conversation_id, bind_openclaw_reply(agent_id, conversation_id) AS binding FROM gateway_messages",
            {},
        )
        _ = await world.fixture.db.first.execute("DELETE FROM gateway_report_deliveries", {})
    assert (row["binding"] is None) is seat.group
    return f"agent:main:hook:maraclaw:{row['binding'] or row['conversation_id']}"


async def test_a_side_question_is_answered_once_in_the_chat(world: World, seat: Seat, guest: Guest) -> None:
    key = await _first_turn(world, seat)
    turn = {**_NOTHING, "turns": 1, "messages": 1, "charged": 1}
    assert await _tally(world) == turn

    await seat.say(2, f"{seat.prefix}/btw which file?")
    await seat.say(2, f"{seat.prefix}/btw which file?")

    assert await _tally(world) == {**turn, "charged": 2}
    assert len(guest.work) == 1
    await guest.run()

    assert guest.asked == [(key, "which file?")]
    assert await _tally(world) == {**turn, "charged": 2, "replies": 1, "intents": 1}
    (reply,) = await _select(
        world,
        "SELECT g.sender_user_id, s.external_conv_id FROM gateway_messages g JOIN gateway_report_deliveries d "
        "ON d.message_id = g.id JOIN chat_sessions s ON s.id = d.destination_id",
    )
    assert reply == {"sender_user_id": world.fixture.sender_id, "external_conv_id": seat.conversation}
    await _delivered_once(world)
    assert world.sent == [(seat.provider, seat.destination, "Side question: which file?\n\nMain.py.")]


async def test_fixed_replies_reach_the_chat_without_a_guest_or_a_charge(
    world: World, telegram_chat: TelegramChat, guest: Guest
) -> None:
    for number, text in enumerate(["/btw", "/side too early?"], start=1):
        for _ in range(2):
            assert (await telegram_chat.say(number, text)).status_code == 200
        assert await relay.relay_batch() == 1

    assert guest.work == []
    assert await _tally(world) == {**_NOTHING, "replies": 2, "intents": 2}
    assert [text for _, _, text in world.sent] == [
        side.USAGE,
        f"Side question: too early?\n\n{side.NOTHING_YET}",
    ]


async def test_an_unlinked_sender_cannot_ask(world: World, guest: Guest) -> None:
    from tests.test_chat_goal_channels_postgres import _telegram

    async with _telegram(world, linked=False) as chat:
        assert (await chat.say(1, "/btw which file?")).status_code == 200

    assert guest.work == []
    assert await _tally(world) == _NOTHING
