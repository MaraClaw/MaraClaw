"""The web side question through the real chat handler, session manager and PostgreSQL, like the web ``/goal`` tests."""

import asyncio
from collections.abc import Coroutine
from uuid import UUID, uuid4

import pytest

from app.api import websocket as ws_api
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.db.session import get_connection
from app.records.agent import AgentRecord
from app.services import chat_side_question as side, chat_submissions
from app.services.chat_message_projection import ChatMessageEntry, project_messages
from app.services.openclaw_gateway_rpc import SideAnswer
from app.services.openclaw_routing import NoCompanyModelError
from app.services.quota_guard import QuotaExceeded
from test_chat_goal_service_postgres import Seat, World, count
from test_chat_goal_web_postgres import Chat

pytest_plugins = ("test_chat_goal_web_postgres",)


class Guest:
    """The guest and the scheduler: accepted questions wait in ``work`` until a test runs them."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.work: list[Coroutine[object, object, None]] = []

    async def ask(self, _agent: AgentRecord, _id: UUID, _key: str, question: str, _seconds: int) -> SideAnswer:
        self.asked.append(question)
        return SideAnswer("Main.py.", None)

    def schedule(self, work: Coroutine[object, object, None], _description: str) -> None:
        assert get_connection() is not None
        self.work.append(work)

    async def run(self) -> None:
        due, self.work = self.work, []
        for item in due:
            await item


@pytest.fixture
async def guest(world: World, chat: Chat, monkeypatch: pytest.MonkeyPatch):
    state = Guest()
    monkeypatch.setattr(side, "ask_side_question", state.ask)
    monkeypatch.setattr(side, "schedule_background_task", state.schedule)
    await world.db.execute(
        "SELECT bind_openclaw_reply(%(agent)s, %(session)s)",
        {"agent": world.pro.agent.id, "session": str(world.pro.web.id)},
    )
    yield state
    for item in state.work:
        item.close()


async def _history(seat: Seat) -> list[ChatMessageEntry]:
    rows = await chat_message_dao.list_for_session(conversation_id=str(seat.web.id), limit=20)
    return await project_messages(rows, "web")


async def test_a_side_question_is_accepted_without_a_turn_and_charged_like_one(
    world: World, chat: Chat, guest: Guest
) -> None:
    seat = world.pro

    said = await chat.say(seat, "/btw which file?")

    assert said.shapes() == [("turn_accepted", None), ("done", "user")]
    echo = said.frames[1]
    assert echo["turn_id"] == echo["message_id"] == said.message_id()
    assert await chat.gateway_rows(seat) == 0
    assert await chat.charged(seat) == 1
    assert chat.prepared == ["/btw which file?"]
    assert len(guest.work) == 1

    await guest.run()

    assert guest.asked == ["which file?"]
    question, answer = await _history(seat)
    assert (question["message_id"], question.get("side_question_id")) == (said.message_id(), said.message_id())
    assert (answer["role"], answer["content"]) == ("assistant", "Side question: which file?\n\nMain.py.")
    assert answer.get("side_question_id") == said.message_id()


async def test_an_open_socket_gets_the_answer_when_it_is_ready(world: World, chat: Chat, guest: Guest) -> None:
    seat = world.pro
    said = await chat.say(seat, "/side which file?")
    sent: list[dict[str, object]] = []

    async def send(_agent: str, _session: str, event: dict[str, object], *, user_id: str | None = None) -> int:
        assert user_id == str(seat.user.id)
        sent.append(event)
        return 1

    chat.monkeypatch.setattr(ws_api.manager, "send_to_session", send)
    await guest.run()

    (event,) = sent
    assert event["type"] == "done"
    assert event["message_id"] == event["entry_id"] == event["turn_id"] != said.message_id()
    assert event["client_submission_id"] == str(said.submission_id)


async def test_an_ordinary_message_has_no_side_question_id(world: World, chat: Chat, guest: Guest) -> None:
    said = await chat.say(world.pro, "hello")

    assert said.shapes() == [("turn_accepted", None), ("done", "user"), ("status", None)]
    assert "turn_id" not in said.frames[1]
    assert await chat.gateway_rows(world.pro) == 1
    assert ["side_question_id" in entry for entry in await _history(world.pro)] == [False]
    assert guest.work == []


async def test_an_empty_side_question_is_answered_at_once_and_free(world: World, chat: Chat, guest: Guest) -> None:
    seat = world.pro

    said = await chat.say(seat, "/btw")

    assert said.shapes() == [("turn_accepted", None), ("done", "user"), ("done", "assistant")]
    ack = said.ack()
    assert ack["content"] == side.USAGE
    assert ack["client_submission_id"] == str(said.submission_id)
    assert guest.work == []
    assert await chat.charged(seat) == 0
    assert [entry.get("side_question_id") for entry in await _history(seat)] == [said.message_id()] * 2


async def test_a_second_open_question_is_refused_in_the_chat_and_free(world: World, chat: Chat, guest: Guest) -> None:
    seat = world.pro
    _ = await chat.say(seat, "/btw first?")

    said = await chat.say(seat, "/btw second?")

    assert said.ack()["content"] == f"Side question: second?\n\n{side.ALREADY_OPEN}"
    assert await chat.charged(seat) == 1
    assert len(guest.work) == 1


async def test_a_resend_never_asks_or_charges_again_and_gets_a_posted_answer(
    world: World, chat: Chat, guest: Guest
) -> None:
    seat = world.pro
    first = await chat.say(seat, "/btw which file?")

    waiting = await chat.say(seat, "/btw which file?", submission_id=first.submission_id)
    assert waiting.shapes() == [("turn_accepted", None)]
    assert len(guest.work) == 1
    await guest.run()
    replay = await chat.say(seat, "/btw which file?", submission_id=first.submission_id)

    assert replay.shapes() == [("turn_accepted", None), ("done", "assistant")]
    assert replay.ack()["content"] == "Side question: which file?\n\nMain.py."
    assert replay.ack()["client_submission_id"] == str(first.submission_id)
    assert guest.asked == ["which file?"]
    assert await chat.charged(seat) == 1


async def test_a_side_question_is_refused_for_the_reasons_of_a_turn(world: World, chat: Chat, guest: Guest) -> None:
    seat = world.pro
    chat.refuse_prepare = NoCompanyModelError("No model")

    said = await chat.say(seat, "/btw which file?")

    assert [(frame["type"], frame.get("reason")) for frame in said.frames] == [("turn_rejected", "no_company_model")]
    assert await _history(seat) == []
    assert guest.work == []
    assert await count(world, "SELECT count(*) FROM chat_side_questions") == 0


async def test_a_side_question_over_the_quota_leaves_nothing(world: World, chat: Chat, guest: Guest) -> None:
    async def refuse(_agent: AgentRecord) -> None:
        raise QuotaExceeded("limit reached", quota_type="agent_daily_messages")

    chat.monkeypatch.setattr(chat_submissions, "charge_agent_daily_message", refuse)
    said = await chat.say(world.pro, "/btw which file?")

    assert [(frame["type"], frame.get("reason")) for frame in said.frames] == [("turn_rejected", "quota_exceeded")]
    assert await _history(world.pro) == []
    assert await count(world, "SELECT count(*) FROM chat_side_questions") == 0


@pytest.mark.parametrize("text", ["please /btw which file?", "/btwx", "[image_data:abc] /btw", "/btw [image_data:abc]"])
async def test_other_text_stays_an_ordinary_turn(world: World, chat: Chat, guest: Guest, text: str) -> None:
    said = await chat.say(world.pro, text)

    assert said.shapes()[-1] == ("status", None)
    assert await chat.gateway_rows(world.pro) == 1
    assert guest.work == []


async def test_a_side_question_does_not_wait_for_the_turn_of_its_chat(world: World, chat: Chat, guest: Guest) -> None:
    seat = world.pro
    turn = await chat.say(seat, "write the report")
    asked = await chat.say(seat, "/btw which file?")

    await guest.run()

    assert guest.asked == ["which file?"]
    pending = await world.db.fetchall("SELECT status::text AS status FROM gateway_messages", {})
    assert [row["status"] for row in pending] == ["pending"]
    assert [entry.get("side_question_id") for entry in await _history(seat)] == [None, *[asked.message_id()] * 2]
    assert turn.message_id() != asked.message_id()


async def test_two_tabs_asking_at_once_open_one_question(world: World, chat: Chat, guest: Guest) -> None:
    seat = world.pro
    session = await chat_session_dao.get(seat.web.id)
    assert session is not None

    async def submit(text: str) -> chat_submissions.AcceptedSubmission:
        return await chat_submissions.accept_submission(
            chat_submissions.ChatSubmission(client_submission_id=uuid4(), content=text),
            user=seat.user,
            agent=seat.agent,
            session_id=session.id,
        )

    accepted = await asyncio.gather(submit("/btw one?"), submit("/btw two?"))

    opened = [one.side for one in accepted if one.side is not None and one.side.finished_at is None]
    assert len(opened) == 1
    assert len(guest.work) == 1
    assert await chat.charged(seat) == 1
