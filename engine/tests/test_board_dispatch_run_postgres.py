"""A claimed board dispatch's run, settled from what its tools confirmed and never from what the model said: the real
board tools behind a scripted model, on real PostgreSQL. A write that may have run is never run again."""

import asyncio
import json
from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from app.core.domain.boards import BoardToolName
from app.core.json_types import str_from_row
from app.dao.board_dispatch_dao import board_dispatch_dao
from app.services import board_dispatch
from app.services.board_dispatch import DispatchDeps, process_dispatch
from app.services.board_dispatch_effects import MAX_CALLS
from app.services.board_dispatch_end import fail_exhausted
from app.services.board_dispatch_settlement import (
    NO_MODEL,
    POLICY,
    QUOTA_SPENT,
    RUN_FAILED,
    UNKNOWN_OUTCOME,
    UPDATE_PENDING,
)
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus, OneshotTask
from app.services.openclaw_model_selection import NoCompanyModelError
from app.services.openclaw_update_gate import OpenClawUpdateGateError
from board_agent_pg_fixtures import handed, turn_boards_off
from board_dispatch_fixtures import agents_of_acme, database_now, dispatch_row, robot, row_of
from board_dispatch_service_fixtures import (
    LAPSE,
    Call,
    CrashError,
    ScriptedAgent,
    claim_at,
    notices,
    queued,
    soon,
    work,
)
from board_tickets_pg_fixtures import Tickets, people_scenario, tickets

__all__ = ["people_scenario", "tickets"]

READ, COMMENT, MOVE, EDIT = (
    BoardToolName.GET_TICKET,
    BoardToolName.ADD_COMMENT,
    BoardToolName.MOVE_TICKET,
    BoardToolName.UPDATE_TICKET,
)


def on(ticket: UUID, tool: BoardToolName, **arguments: str) -> Call:
    """A call of a board tool on ``ticket``."""
    return Call(tool.value, {"ticket_id": str(ticket), **arguments})


async def comments_on(t: Tickets, ticket: UUID) -> list[str]:
    rows = await t.s.db.fetchall("SELECT body FROM board_comments WHERE ticket_id = %s ORDER BY created_at", (ticket,))
    return [str_from_row(row["body"]) for row in rows]


async def test_a_run_through_the_real_tools_leaves_exactly_the_comment_and_the_move_and_is_done(tickets: Tickets):
    # Given a dispatch for an agent that reads its ticket, answers in a comment and moves the ticket to Doing.
    q = await queued(tickets)
    model = q.model(
        on(q.ticket, READ), on(q.ticket, COMMENT, body="On it"), on(q.ticket, MOVE, to_column_id=str(tickets.doing))
    )
    now = await soon(tickets)

    # When a worker works it.
    await work(model, now)

    # Then the board holds exactly that one comment and that move, and the row is done with every write confirmed.
    assert await tickets.s.db.fetchall("SELECT author_kind, body FROM board_comments") == [
        {"author_kind": "agent", "body": "On it"}
    ]
    assert (await tickets.row(q.ticket))["column_id"] == tickets.doing
    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["detail"], row["claim_token"], row["finished_at"]) == ("done", "", None, now)
    assert row["effects"] == {"inflight": None, "confirmed": ["board_add_comment", "board_move_ticket"]}
    assert (len(model.executed), model.refusals) == (3, [])
    assert await notices(tickets, "oa") == []


async def test_a_run_that_finishes_without_writing_is_done_and_silent(tickets: Tickets):
    q = await queued(tickets)
    model = q.model(on(q.ticket, READ))

    await work(model, await soon(tickets))

    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["effects"]) == ("done", {})
    assert await notices(tickets, "oa") == []


async def test_a_run_that_fails_before_any_write_is_retried_after_growing_delays_then_failed_with_one_notice(
    tickets: Tickets,
):
    # Given a model whose runs always fail.
    q = await queued(tickets)
    model = q.model(status=OneshotStatus.FAILED)

    # When the dispatch is claimed again each time it falls due.
    first = await soon(tickets)
    await work(model, first)
    after_first = await row_of(tickets, q.dispatch)
    assert await board_dispatch_dao.claim(POLICY, now=first + timedelta(seconds=29)) is None
    second = first + timedelta(seconds=30)
    await work(model, second)
    after_second = await row_of(tickets, q.dispatch)
    third = second + timedelta(minutes=2)
    await work(model, third)
    after_third = await row_of(tickets, q.dispatch)

    # Then each failure waited 30 s and then 2 min, the third attempt failed it for good, and only that one told its mentioner.
    assert (after_first["state"], after_first["detail"], after_first["attempts"], after_first["available_at"]) == (
        "pending",
        RUN_FAILED,
        1,
        first + timedelta(seconds=30),
    )
    assert (after_second["state"], after_second["attempts"], after_second["available_at"]) == (
        "pending",
        2,
        second + timedelta(minutes=2),
    )
    assert (after_third["state"], after_third["detail"], after_third["attempts"], after_third["finished_at"]) == (
        "failed",
        RUN_FAILED,
        3,
        third,
    )
    assert len(model.tasks) == 3
    assert [notice["body"] for notice in await notices(tickets, "oa")] == [RUN_FAILED]
    assert await board_dispatch_dao.claim(POLICY, now=third + LAPSE) is None


@pytest.mark.parametrize(
    ("status", "raises", "detail"),
    [
        pytest.param(OneshotStatus.QUOTA, None, QUOTA_SPENT, id="quota-spent"),
        pytest.param(OneshotStatus.FINISHED, NoCompanyModelError("no model"), NO_MODEL, id="no-company-model"),
        pytest.param(
            OneshotStatus.FINISHED, OpenClawUpdateGateError("update_pending", 503), UPDATE_PENDING, id="update-gate"
        ),
    ],
)
async def test_a_refusal_no_retry_can_change_fails_the_dispatch_at_once_with_one_notice(
    tickets: Tickets, status: OneshotStatus, raises: Exception | None, detail: str
):
    q = await queued(tickets)
    model = q.model(status=status, raises=raises)
    now = await soon(tickets)

    await work(model, now)

    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["detail"], row["attempts"], row["finished_at"]) == ("failed", detail, 1, now)
    assert [notice["body"] for notice in await notices(tickets, "oa")] == [detail]


async def test_calls_outside_the_task_never_run(tickets: Tickets):
    # Given a second ticket the agent was not mentioned on, and a model that tries it, then a tool outside the four.
    q = await queued(tickets)
    other = await tickets.seed()
    model = q.model(
        on(other, COMMENT, body="Wrong ticket"),
        Call("send_channel_message", {"ticket_id": str(q.ticket), "member_name": "Ana", "message": "hi"}),
        on(q.ticket, COMMENT, body="Right ticket"),
    )

    # When the dispatch runs.
    await work(model, await soon(tickets))

    # Then only the call on the mentioned ticket ran.
    assert [call.arguments["body"] for call in model.executed] == ["Right ticket"]
    assert len(model.refusals) == 2
    assert await comments_on(tickets, other) == []
    assert await comments_on(tickets, q.ticket) == ["Right ticket"]
    assert (await row_of(tickets, q.dispatch))["effects"] == {"inflight": None, "confirmed": ["board_add_comment"]}


async def test_the_thirteenth_call_ends_the_run_and_a_run_that_wrote_nothing_is_tried_again(tickets: Tickets):
    q = await queued(tickets)
    model = q.model(*[on(q.ticket, READ) for _ in range(MAX_CALLS + 1)])

    first = await soon(tickets)
    await work(model, first)

    assert len(model.executed) == MAX_CALLS
    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["detail"], row["available_at"]) == ("pending", RUN_FAILED, first + timedelta(seconds=30))


async def test_a_run_past_its_deadline_is_cut_off_and_tried_again(tickets: Tickets, monkeypatch: pytest.MonkeyPatch):
    # Given a model that never answers, and a deadline of a twentieth of a second.
    q = await queued(tickets)
    monkeypatch.setattr(board_dispatch, "RUN_DEADLINE_SECONDS", 0.05)

    async def hang(agent_id: UUID, task: OneshotTask) -> OneshotOutcome:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    now = await soon(tickets)

    # When the dispatch is processed.
    await process_dispatch(await claim_at(now), DispatchDeps(hang, lambda: now))

    # Then it was cut off and settled for another attempt.
    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["detail"], row["attempts"]) == ("pending", RUN_FAILED, 1)


async def test_a_write_of_unknown_outcome_blocks_the_next_write_and_fails_the_dispatch_without_a_retry(
    tickets: Tickets,
):
    # Given a first write whose tool answered with an error raised after the work, and a second write after it.
    q = await queued(tickets)
    unknown = Call(
        COMMENT.value,
        {"ticket_id": str(q.ticket), "body": "x"},
        result="Tool execution error (board_add_comment): OSError",
    )
    model = q.model(unknown, on(q.ticket, EDIT, title="Renamed"))

    # When the dispatch runs.
    await work(model, await soon(tickets))

    # Then the second write was refused, the dispatch failed as one that may have run, and its mentioner was told once.
    assert (len(model.executed), len(model.refusals)) == (1, 1)
    assert (await tickets.row(q.ticket))["title"] == "Ticket"
    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["detail"]) == ("failed", UNKNOWN_OUTCOME)
    assert row["effects"] == {"inflight": "board_add_comment", "confirmed": []}
    assert [notice["body"] for notice in await notices(tickets, "oa")] == [UNKNOWN_OUTCOME]


async def test_a_write_the_tool_refused_does_not_count_and_does_not_block_the_run(tickets: Tickets):
    # Given a write the tool refuses outright (nothing to change), followed by a write that works.
    q = await queued(tickets)
    model = q.model(on(q.ticket, EDIT), on(q.ticket, COMMENT, body="Done"))

    await work(model, await soon(tickets))

    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["effects"]) == ("done", {"inflight": None, "confirmed": ["board_add_comment"]})
    assert await comments_on(tickets, q.ticket) == ["Done"]
    assert await notices(tickets, "oa") == []


async def test_two_saves_of_one_mention_give_one_dispatch_and_one_run(tickets: Tickets):
    # Given a ticket created with an agent mention, the same create sent again, and its description saved again.
    (agent,) = await agents_of_acme(tickets, 1)
    path = f"/boards/{tickets.roadmap}/tickets"
    body = {
        "id": str(uuid4()),
        "column_id": str(tickets.todo),
        "title": "Once",
        "description": "@A",
        "mentions": [robot(agent)],
    }
    created = await tickets.call("oa", "POST", path, body)
    again = await tickets.call("oa", "POST", path, body)
    ticket = UUID(created.json()["id"])
    edit = {"expected_version": 1, "description": "@A again", "mentions": [robot(agent)]}
    edited = await tickets.call("oa", "PATCH", f"{path}/{ticket}", edit)
    assert (created.status_code, again.status_code, edited.status_code) == (201, 200, 200)

    # When workers claim until nothing is left.
    model = ScriptedAgent(tickets.id("oa"), (on(ticket, COMMENT, body="On it"),))
    now = await soon(tickets)
    await work(model, now)

    # Then one dispatch ran once, and nothing else is claimable.
    assert len(model.tasks) == 1
    assert await comments_on(tickets, ticket) == ["On it"]
    assert await board_dispatch_dao.claim(POLICY, now=now + LAPSE) is None


async def test_a_worker_killed_after_the_claim_and_before_any_write_is_retried_after_the_lease_and_runs_once(
    tickets: Tickets,
):
    # Given a worker that dies after claiming the dispatch and before its model makes any call.
    q = await queued(tickets)
    now = await soon(tickets)
    killed = q.model(CrashError())
    with pytest.raises(CrashError):
        await work(killed, now)

    # When the lease still stands nobody can claim it, and once it lapses another worker does and runs it.
    assert await board_dispatch_dao.claim(POLICY, now=now + LAPSE - timedelta(seconds=2)) is None
    survivor = q.model(on(q.ticket, COMMENT, body="On it"))
    await work(survivor, now + LAPSE)

    # Then it ran exactly once, on the second attempt.
    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["attempts"]) == ("done", 2)
    assert (killed.executed, len(survivor.executed)) == ([], 1)
    assert await comments_on(tickets, q.ticket) == ["On it"]


async def test_a_lease_that_lapses_after_a_write_began_never_runs_the_model_again(tickets: Tickets):
    # Given a worker that dies after the comment was written and before the tool's answer was recorded.
    q = await queued(tickets)
    now = await soon(tickets)
    killed = q.model(Call(COMMENT.value, {"ticket_id": str(q.ticket), "body": "On it"}, crash_before_answer=True))
    with pytest.raises(CrashError):
        await work(killed, now)
    assert (await row_of(tickets, q.dispatch))["effects"] == {"inflight": "board_add_comment", "confirmed": []}

    # When the lease lapses and another worker claims the row.
    second = q.model(on(q.ticket, COMMENT, body="Again"))
    await work(second, now + LAPSE)

    # Then no model ran: the dispatch failed as one that may have run, with one notice, and the comment exists once.
    assert second.tasks == []
    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["detail"], row["attempts"]) == ("failed", UNKNOWN_OUTCOME, 2)
    assert await comments_on(tickets, q.ticket) == ["On it"]
    assert [notice["body"] for notice in await notices(tickets, "oa")] == [UNKNOWN_OUTCOME]


async def test_a_lease_that_lapses_after_every_write_was_confirmed_ends_done_without_another_run(tickets: Tickets):
    # Given a worker that dies after its comment was confirmed.
    q = await queued(tickets)
    now = await soon(tickets)
    killed = q.model(on(q.ticket, COMMENT, body="On it"), CrashError())
    with pytest.raises(CrashError):
        await work(killed, now)

    # When the lease lapses and another worker claims the row.
    second = q.model(on(q.ticket, COMMENT, body="Again"))
    await work(second, now + LAPSE)

    # Then the dispatch is done without a run or a notice, and the comment exists once.
    assert second.tasks == []
    assert (await row_of(tickets, q.dispatch))["state"] == "done"
    assert await comments_on(tickets, q.ticket) == ["On it"]
    assert await notices(tickets, "oa") == []


async def test_a_run_cancelled_mid_flight_hands_the_row_back_for_the_next_worker(tickets: Tickets):
    # Given a model that is still working when its worker is cancelled.
    q = await queued(tickets)
    entered = asyncio.Event()

    async def working(agent_id: UUID, task: OneshotTask) -> OneshotOutcome:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    now = await soon(tickets)
    run = asyncio.create_task(process_dispatch(await claim_at(now), DispatchDeps(working, lambda: now)))
    await asyncio.wait_for(entered.wait(), 10)

    # When the worker is cancelled.
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    # Then the row is pending again with its attempt refunded, and another worker may claim it at once.
    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["attempts"], row["claim_token"], row["lease_expires_at"]) == ("pending", 0, None, None)
    assert (await claim_at(now)).id == q.dispatch


async def test_a_worker_that_lost_its_claim_settles_nothing_and_notifies_nobody(tickets: Tickets):
    # Given a dispatch that must be skipped, claimed by a worker whose lease then lapsed and was taken by another.
    q = await queued(tickets)
    await turn_boards_off(tickets, q.agent, q.ticket)
    now = await soon(tickets)
    stale = await claim_at(now)
    holder = await claim_at(now + LAPSE)

    # When the first worker finishes its work.
    await process_dispatch(stale, q.model().deps(now + LAPSE))

    # Then the row is still the second worker's and nobody was notified.
    row = await row_of(tickets, q.dispatch)
    assert (row["state"], row["claim_token"]) == ("running", holder.claim_token)
    assert await notices(tickets, "oa") == []


async def test_rows_out_of_attempts_are_failed_with_one_notice_each_and_a_second_sweep_adds_none(tickets: Tickets):
    # Given a dispatch out of attempts with nothing written and one whose last attempt began a write, then lapsed.
    _, ticket = await handed(tickets)
    spent, begun = await agents_of_acme(tickets, 2)
    before = await database_now(tickets)
    plain = await dispatch_row(tickets, spent, ticket, attempts=3, by=tickets.id("oa"))
    interrupted = await dispatch_row(
        tickets,
        begun,
        ticket,
        attempts=3,
        by=tickets.id("bm"),
        state="running",
        claim_token=uuid4(),
        lease_expires_at=before - timedelta(minutes=1),
        effects=json.dumps({"inflight": "board_move_ticket", "confirmed": []}),
    )
    now = await soon(tickets)

    # When the worker sweeps twice.
    await fail_exhausted(now)
    await fail_exhausted(now)

    # Then each failed with the detail its effects call for, and each mentioner has the one notice.
    assert ((await row_of(tickets, plain))["state"], (await row_of(tickets, plain))["detail"]) == ("failed", RUN_FAILED)
    assert ((await row_of(tickets, interrupted))["state"], (await row_of(tickets, interrupted))["detail"]) == (
        "failed",
        UNKNOWN_OUTCOME,
    )
    assert [notice["body"] for notice in await notices(tickets, "oa")] == [RUN_FAILED]
    assert [notice["body"] for notice in await notices(tickets, "bm")] == [UNKNOWN_OUTCOME]
