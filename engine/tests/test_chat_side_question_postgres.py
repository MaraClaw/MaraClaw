"""Side questions (``/btw``) against a real throwaway PostgreSQL: one row, one ask, one answer, whatever stops in between.

Opt-in like the ``/goal`` service tests whose world it shares: set ``BOOTSTRAP_TEST_DATABASE_URL`` to a throwaway
database (``scripts/pg-throwaway.sh``). The guest (``ask_side_question``), the scheduler and the sockets are fakes.
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.core.acl_locks import lock_agent, lock_tenants, lock_user
from app.core.json_types import uuid_from_row
from app.dao.chat_dao import chat_message_dao
from app.dao.chat_side_question_dao import chat_side_question_dao
from app.db.errors import DbOverloadError
from app.db.session import connection_ctx, get_connection
from app.records.agent import AgentRecord
from app.records.chat import ChatMessageRecord, ChatSessionRecord
from app.records.chat_side_question import ChatSideQuestionRecord
from app.records.user import UserRecord
from app.services import chat_side_question as side
from app.services.chat_side_question import (
    ALREADY_OPEN,
    ASK_AGAIN,
    CHAT_TOO_LARGE,
    NEEDS_UPDATE,
    NOTHING_YET,
    TOO_LONG,
    USAGE,
    SideQuestionOrigin,
    record_side_question,
)
from app.services.openclaw_gateway_rpc import SideAnswer
from catalog_seed_fixtures import wait_for_lock_waiters
from test_chat_goal_service_postgres import Seat, World, count

pytest_plugins = ("test_chat_goal_service_postgres",)

type Answerer = Callable[[], Awaitable[SideAnswer]]


@dataclass(slots=True)
class Desk:
    """A world whose guest answers from a script; ``asked`` lists what reached it."""

    world: World
    asked: list[tuple[UUID, str, str, int]] = field(default_factory=list)
    work: list[Coroutine[object, object, None]] = field(default_factory=list)
    scheduled_in_transaction: list[bool] = field(default_factory=list)
    reply: Answerer | None = None

    async def binding(self, seat: Seat) -> UUID:
        """The guest conversation of the seat's web chat, as a claimed turn creates it."""
        value = await self.world.db.fetchval(
            "SELECT bind_openclaw_reply(%(agent)s, %(session)s)", {"agent": seat.agent.id, "session": str(seat.web.id)}
        )
        return uuid_from_row(value)

    async def ask(self, seat: Seat, question: str) -> ChatSideQuestionRecord:
        """Accept a web side question: its chat row and its record in one transaction, as the accept path does."""
        message = ChatMessageRecord(
            id=uuid4(),
            agent_id=seat.agent.id,
            user_id=seat.user.id,
            role="user",
            content=f"/btw {question}",
            conversation_id=str(seat.web.id),
            client_submission_id=uuid4(),
            submission_fingerprint="v1:" + "1" * 64,
        )
        async with connection_ctx():
            assert await chat_message_dao.reserve_submission(message) is not None
            return await record_side_question(
                question, SideQuestionOrigin(seat.agent, seat.user, seat.web, seat.web, message.id)
            )

    async def ask_in(self, seat: Seat, question: str, session: ChatSessionRecord) -> ChatSideQuestionRecord:
        """Accept a side question of a provider chat, which stores no chat row."""
        async with connection_ctx():
            return await record_side_question(question, SideQuestionOrigin(seat.agent, seat.user, session, session))

    async def run(self) -> None:
        due, self.work = self.work, []
        for item in due:
            await item

    async def answers(self, session: ChatSessionRecord) -> list[str]:
        rows = await self.world.db.fetchall(
            "SELECT content FROM chat_messages WHERE conversation_id = %(id)s AND role = 'assistant' ORDER BY created_at",
            {"id": str(session.id)},
        )
        return [str(row["content"]) for row in rows]

    async def is_open(self, question_id: UUID) -> bool:
        return (
            await count(
                self.world,
                "SELECT count(*) FROM chat_side_questions WHERE id = %(id)s AND finished_at IS NULL",
                id=question_id,
            )
            == 1
        )

    async def lapse(self) -> None:
        await self.world.db.execute("UPDATE chat_side_questions SET expires_at = now() - interval '1 second'")


@pytest.fixture
async def desk(world: World, monkeypatch: pytest.MonkeyPatch):
    state = Desk(world)

    async def ask(agent: AgentRecord, question_id: UUID, session_key: str, question: str, seconds: int) -> SideAnswer:
        assert get_connection() is None
        state.asked.append((question_id, session_key, question, seconds))
        return await state.reply() if state.reply is not None else SideAnswer("Forty-two.", None)

    def schedule(work: Coroutine[object, object, None], _description: str) -> None:
        state.work.append(work)
        state.scheduled_in_transaction.append(get_connection() is not None)

    monkeypatch.setattr(side, "ask_side_question", ask)
    monkeypatch.setattr(side, "schedule_background_task", schedule)
    for seat in (world.pro, world.ultra):
        await world.db.execute(
            "UPDATE chat_sessions SET source_channel = 'web', is_primary = TRUE WHERE id = %(id)s", {"id": seat.web.id}
        )
    yield state
    for item in state.work:
        item.close()


async def test_an_answer_is_posted_once_under_the_question(desk: Desk) -> None:
    seat = desk.world.pro
    binding = await desk.binding(seat)

    record = await desk.ask(seat, "what is\nthe   answer?")
    assert record.finished_at is None
    await desk.run()

    assert desk.asked == [
        (record.id, f"agent:main:hook:maraclaw:{binding}", "what is\nthe   answer?", side.ANSWER_SECONDS)
    ]
    assert await desk.answers(seat.web) == ["Side question: what is the answer?\n\nForty-two."]
    assert not await desk.is_open(record.id)
    question = await chat_message_dao.get(record.id)
    assert question is not None
    ((agent_id, session_id, event, user_id),) = desk.world.runs.done
    assert (agent_id, session_id, user_id) == (str(seat.agent.id), str(seat.web.id), str(seat.user.id))
    assert event == {
        "type": "done",
        "role": "assistant",
        "content": "Side question: what is the answer?\n\nForty-two.",
        "message_id": str(record.answer_id),
        "entry_id": str(record.answer_id),
        "turn_id": str(record.answer_id),
        "client_submission_id": str(question.client_submission_id),
    }
    assert await side.side_answer_event(record) == event

    await side.answer_side_question(record.id)
    assert len(desk.asked) == 1
    assert len(await desk.answers(seat.web)) == 1


async def test_a_long_question_is_cut_in_its_answer(desk: Desk) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)

    _ = await desk.ask(seat, "x" * 500)
    await desk.run()

    (answer,) = await desk.answers(seat.web)
    assert answer == "Side question: " + "x" * 197 + "...\n\nForty-two."
    assert desk.asked[0][2] == "x" * 500


async def test_fixed_replies_reach_no_guest(desk: Desk) -> None:
    seat = desk.world.pro

    empty = await desk.ask(seat, "")
    early = await desk.ask(seat, "anything yet?")

    assert empty.finished_at is not None
    assert early.finished_at is not None
    assert desk.work == []
    assert await desk.answers(seat.web) == [USAGE, f"Side question: anything yet?\n\n{NOTHING_YET}"]
    rows = await chat_message_dao.list_for_session(conversation_id=str(seat.web.id), limit=10)
    assert [row.id for row in rows] == [empty.id, empty.answer_id, early.id, early.answer_id]
    event = await side.side_answer_event(empty)
    assert event is not None
    assert event["content"] == USAGE


async def test_a_member_has_one_open_question_per_agent(desk: Desk) -> None:
    seat = desk.world.ultra
    _ = await desk.binding(seat)
    first = await desk.ask(seat, "first?")

    second = await desk.ask(seat, "second?")

    assert first.finished_at is None
    assert second.finished_at is not None
    assert await desk.answers(seat.web) == [f"Side question: second?\n\n{ALREADY_OPEN}"]
    await desk.run()
    assert [question for _, _, question, _ in desk.asked] == ["first?"]
    assert (await desk.ask(seat, "third?")).finished_at is None


async def test_a_provider_chat_gets_its_answer_through_the_relay(desk: Desk) -> None:
    seat = desk.world.pro
    _ = await chat_message_dao.insert_message(
        agent_id=seat.agent.id, user_id=seat.user.id, role="user", content="hi", conversation_id=str(seat.im.id)
    )

    record = await desk.ask_in(seat, "in the group?", seat.im)
    await desk.run()

    assert desk.asked[0][1] == f"agent:main:hook:maraclaw:{seat.im.id}"
    (row,) = await desk.world.db.fetchall(
        "SELECT g.id, g.result, g.status, g.conversation_id, d.destination_id FROM gateway_messages g "
        "JOIN gateway_report_deliveries d ON d.message_id = g.id",
        {},
    )
    assert row == {
        "id": record.answer_id,
        "result": "Side question: in the group?\n\nForty-two.",
        "status": "completed",
        "conversation_id": None,
        "destination_id": seat.im.id,
    }
    assert await desk.answers(seat.im) == []
    assert desk.world.runs.done == []
    assert desk.world.runs.wakes == 1


@pytest.mark.parametrize(
    ("code", "notice"),
    [
        ("gateway_outdated", NEEDS_UPDATE),
        ("openclaw_update_required", NEEDS_UPDATE),
        ("openclaw_update_in_progress", NEEDS_UPDATE),
        ("total_timeout", TOO_LONG),
        ("exec_timeout", TOO_LONG),
        ("side_chat_too_large", CHAT_TOO_LARGE),
        ("side_failed", ASK_AGAIN),
        ("guest_unavailable", ASK_AGAIN),
    ],
)
async def test_a_refusal_becomes_a_fixed_notice(desk: Desk, code: str, notice: str) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)

    async def refuse() -> SideAnswer:
        return SideAnswer("run `openclaw logs --follow`", code)

    desk.reply = refuse
    _ = await desk.ask(seat, "why?")
    await desk.run()

    assert await desk.answers(seat.web) == [f"Side question: why?\n\n{notice}"]


@pytest.mark.parametrize("failure", [RuntimeError, TimeoutError])
async def test_an_unexpected_failure_still_answers(desk: Desk, failure: type[Exception]) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)

    async def explode() -> SideAnswer:
        raise failure("secret detail")

    desk.reply = explode
    _ = await desk.ask(seat, "why?")
    await desk.run()

    assert await desk.answers(seat.web) == [f"Side question: why?\n\n{ASK_AGAIN}"]


async def test_the_recovery_pass_answers_an_abandoned_question_once(desk: Desk) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)
    record = await desk.ask(seat, "still there?")

    await side.run_pass()
    assert await desk.is_open(record.id)
    await desk.lapse()
    await side.run_pass()
    await side.run_pass()

    assert await desk.answers(seat.web) == [f"Side question: still there?\n\n{ASK_AGAIN}"]
    assert desk.asked == []
    # The process that accepted it was only slow: its late start asks nothing and posts nothing.
    await desk.run()
    assert desk.asked == []
    assert len(await desk.answers(seat.web)) == 1


async def test_the_recovery_pass_stops_when_draining(desk: Desk) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)
    record = await desk.ask(seat, "later?")
    await desk.lapse()

    await side.run_pass(lambda: True)

    assert await desk.is_open(record.id)


async def test_a_database_failure_leaves_the_question_for_the_next_pass(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)
    record = await desk.ask(seat, "later?")
    await desk.lapse()
    with monkeypatch.context() as broken:

        async def overloaded(*_args: object) -> bool:
            raise DbOverloadError("busy")

        broken.setattr(side, "store_reply", overloaded)
        with pytest.raises(DbOverloadError):
            await side.run_pass()
    assert await desk.is_open(record.id)

    await side.run_pass()

    assert await desk.answers(seat.web) == [f"Side question: later?\n\n{ASK_AGAIN}"]


async def test_an_unusable_reply_chat_ends_the_question_without_blocking_the_pass(desk: Desk) -> None:
    seat = desk.world.pro
    _ = await chat_message_dao.insert_message(
        agent_id=seat.agent.id, user_id=seat.user.id, role="user", content="hi", conversation_id=str(seat.im.id)
    )
    record = await desk.ask_in(seat, "lost?", seat.im)
    await desk.world.db.execute(
        "UPDATE chat_sessions SET external_conv_id = NULL WHERE id = %(id)s", {"id": seat.im.id}
    )
    await desk.lapse()

    await side.run_pass()

    assert not await desk.is_open(record.id)
    assert await count(desk.world, "SELECT count(*) FROM gateway_messages") == 0


async def test_shutdown_hands_the_question_to_the_recovery_pass(desk: Desk) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)
    started = asyncio.Event()

    async def hang() -> SideAnswer:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError

    desk.reply = hang
    record = await desk.ask(seat, "cut off?")
    task = asyncio.create_task(desk.run())
    await asyncio.wait_for(started.wait(), 5)
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await desk.is_open(record.id)

    await side.run_pass()

    assert await desk.answers(seat.web) == [f"Side question: cut off?\n\n{ASK_AGAIN}"]


async def test_a_chat_cleared_while_asking_gets_no_answer(desk: Desk) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)

    async def clear() -> SideAnswer:
        await chat_message_dao.delete_for_conversation(str(seat.web.id))
        return SideAnswer("late", None)

    desk.reply = clear
    record = await desk.ask(seat, "gone?")
    await desk.run()

    assert await desk.answers(seat.web) == []
    assert await chat_side_question_dao.get(record.id) is None
    assert desk.world.runs.done == []


async def test_clear_and_answer_at_once_never_deadlock_nor_leave_an_answer(desk: Desk) -> None:
    seat = desk.world.pro
    for _round in range(10):
        _ = await desk.binding(seat)
        _ = await desk.ask(seat, "race?")
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            _ = group.create_task(desk.run())
            _ = group.create_task(chat_message_dao.delete_for_conversation(str(seat.web.id)))
        # An answer that commits first is cleared with the chat; one that comes second finds its question gone.
        assert await desk.answers(seat.web) == []


@pytest.mark.parametrize("chat", ["web", "provider"])
async def test_an_answer_and_an_access_change_at_once_never_deadlock(desk: Desk, chat: str) -> None:
    seat = desk.world.pro
    if chat == "web":
        _ = await desk.binding(seat)
        _ = await desk.ask(seat, "race?")
    else:
        _ = await chat_message_dao.insert_message(
            agent_id=seat.agent.id, user_id=seat.user.id, role="user", content="hi", conversation_id=str(seat.im.id)
        )
        _ = await desk.ask_in(seat, "race?", seat.im)
    held = asyncio.Event()

    async def change_access() -> None:
        """The lock order of an ownership change: the organization, its members, then the agent."""
        async with connection_ctx() as db:
            await lock_tenants(db, (seat.agent.tenant_id,))
            await lock_user(db, seat.user.id, seat.agent.tenant_id)
            held.set()
            await wait_for_lock_waiters(desk.world.db, 1)
            await lock_agent(db, seat.agent.id, seat.agent.tenant_id)

    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        _ = group.create_task(change_access())
        await held.wait()
        _ = group.create_task(desk.run())

    if chat == "web":
        assert await desk.answers(seat.web) == ["Side question: race?\n\nForty-two."]
    else:
        assert await count(desk.world, "SELECT count(*) FROM gateway_messages") == 1


async def test_a_pending_transfer_cleanup_keeps_the_question_for_a_later_pass(desk: Desk) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)
    record = await desk.ask(seat, "moved?")
    await _pending_transfer(desk, seat)

    await desk.run()
    assert await desk.is_open(record.id)
    assert await desk.answers(seat.web) == []
    # Waiting rows leave the head of the queue, or a full batch of them would block every other question.
    assert await chat_side_question_dao.expired(1) == []
    await desk.lapse()
    await side.run_pass()
    assert await desk.is_open(record.id)
    assert await chat_side_question_dao.expired(1) == []

    await desk.world.db.execute("UPDATE company_transfer_runtime_cleanup SET state = 'completed'", {})
    await desk.lapse()
    await side.run_pass()

    assert desk.asked == []
    assert await desk.answers(seat.web) == [f"Side question: moved?\n\n{ASK_AGAIN}"]


async def test_an_answer_given_under_a_revoked_conversation_is_withheld(desk: Desk) -> None:
    seat = desk.world.pro
    _ = await desk.binding(seat)

    async def revoke() -> SideAnswer:
        await desk.world.db.execute("DELETE FROM openclaw_reply_bindings", {})
        _ = await desk.binding(seat)
        return SideAnswer("from the old conversation", None)

    desk.reply = revoke
    _ = await desk.ask(seat, "whose?")
    await desk.run()

    assert await desk.answers(seat.web) == [f"Side question: whose?\n\n{ASK_AGAIN}"]


@pytest.mark.parametrize("revoked", ["before", "during"])
async def test_a_member_without_access_gets_no_answer(desk: Desk, revoked: str) -> None:
    seat = desk.world.ultra
    colleague = desk.world.colleague
    await desk.world.db.execute("UPDATE agents SET access_mode = 'company' WHERE id = %(id)s", {"id": seat.agent.id})
    web = await _web_chat(desk, seat, colleague)
    guest = replace(seat, user=colleague, web=web)
    _ = await desk.binding(guest)

    async def close() -> SideAnswer:
        await desk.world.db.execute("UPDATE agents SET access_mode = 'custom' WHERE id = %(id)s", {"id": seat.agent.id})
        return SideAnswer("for members only", None)

    record = await desk.ask(guest, "may I?")
    if revoked == "before":
        _ = await close()
    else:
        desk.reply = close
    await desk.run()

    assert await desk.answers(web) == []
    assert not await desk.is_open(record.id)
    assert len(desk.asked) == (0 if revoked == "before" else 1)
    # No answer follows, so the history a member with access again reads does not name a question that waits for one.
    assert await chat_side_question_dao.questions_of([record.id]) == {}


async def _pending_transfer(desk: Desk, seat: Seat) -> None:
    """A company transfer of the seat's agent whose runtime cleanup has not run: every read of the agent answers 423."""
    keys = {"id": uuid4(), "user": seat.user.id, "source": seat.agent.tenant_id, "agent": seat.agent.id}
    await desk.world.db.execute(
        "INSERT INTO company_transfer_requests (id, applicant_user_id, source_tenant_id, target_tenant_id, choice, "
        "method, fee_amount_minor, currency, instructions, status) SELECT %(id)s, %(user)s, %(source)s, t.id, 'paid', "
        "'sso', 0, 'VND', '', 'withdrawn' FROM tenants t WHERE t.id <> %(source)s",
        keys,
    )
    await desk.world.db.execute(
        "INSERT INTO company_transfer_runtime_cleanup (agent_id, transfer_request_id, choice) "
        "VALUES (%(agent)s, %(id)s, 'paid')",
        keys,
    )


async def _web_chat(desk: Desk, seat: Seat, user: UserRecord) -> ChatSessionRecord:
    session_id = uuid4()
    await desk.world.db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel, is_primary) "
        "VALUES (%(id)s, %(agent)s, %(user)s, 'Web', 'web', TRUE)",
        {"id": session_id, "agent": seat.agent.id, "user": user.id},
    )
    return ChatSessionRecord(id=session_id, agent_id=seat.agent.id, user_id=user.id, is_primary=True)


async def test_two_questions_run_in_one_guest_and_a_third_waits(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    seat = desk.world.ultra
    await desk.world.db.execute("UPDATE agents SET access_mode = 'company' WHERE id = %(id)s", {"id": seat.agent.id})
    third = UserRecord(id=uuid4())
    await desk.world.db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(id)s, %(tenant)s, 'Third')",
        {"id": third.id, "tenant": seat.agent.tenant_id},
    )
    others = (desk.world.colleague, third)
    seats = [seat, *[replace(seat, user=user, web=await _web_chat(desk, seat, user)) for user in others]]
    for one in seats:
        _ = await desk.binding(one)
        _ = await desk.ask(one, "all at once?")
    release, two = asyncio.Event(), asyncio.Event()

    async def hold() -> SideAnswer:
        if len(desk.asked) == 2:
            two.set()
        await release.wait()
        return SideAnswer("done", None)

    desk.reply = hold
    waiting = asyncio.Event()
    acquire = asyncio.Semaphore.acquire

    async def watched(slot: asyncio.Semaphore) -> bool:
        if slot.locked():
            waiting.set()
        return await acquire(slot)

    monkeypatch.setattr(asyncio.Semaphore, "acquire", watched)
    works, desk.work = desk.work, []
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        for work in works:
            _ = group.create_task(work)
        await two.wait()
        await waiting.wait()
        assert len(desk.asked) == 2
        release.set()
    assert len(desk.asked) == 3
    for one in seats:
        assert await desk.answers(one.web) == ["Side question: all at once?\n\ndone"]


async def test_the_wait_for_a_thread_of_the_engine_counts_against_the_time(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(side, "SIDE_QUESTION_LANE", SimpleNamespace(size=1))
    monkeypatch.setattr(side, "ANSWER_SECONDS", 1)
    seats = (desk.world.pro, desk.world.ultra)
    for seat in seats:
        _ = await desk.binding(seat)
        _ = await desk.ask(seat, "one thread?")
    first, second = desk.work
    desk.work = []
    begun, release = asyncio.Event(), asyncio.Event()

    async def hold() -> SideAnswer:
        begun.set()
        await release.wait()
        return SideAnswer("done", None)

    desk.reply = hold
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        _ = group.create_task(first)
        await begun.wait()
        await second
        release.set()

    assert len(desk.asked) == 1
    # Only the wait is timed here: the guest call keeps the time itself and says so with a code.
    assert await desk.answers(seats[0].web) == ["Side question: one thread?\n\ndone"]
    assert await desk.answers(seats[1].web) == [f"Side question: one thread?\n\n{TOO_LONG}"]
