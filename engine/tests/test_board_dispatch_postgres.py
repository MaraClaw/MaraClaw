"""The board dispatch queue on real PostgreSQL: accepted in the caller's transaction, claimed one row at a time under a
lease, written only by the holder of the claim token and settled within the table's checks."""

import asyncio
import json
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row

from app.core.domain.boards import BoardDispatchState, BoardToolName
from app.dao.board_dispatch_dao import board_dispatch_dao as dispatches
from app.db.session import connection_ctx
from app.records.board_dispatch import DispatchEffects, DispatchPolicy, DispatchSettlement
from board_agent_pg_fixtures import handed
from board_dispatch_fixtures import (
    accepted,
    agents_of_acme,
    count,
    database_now,
    dispatch_row,
    new_dispatches,
    row_of,
)
from board_page_fixtures import add_comment
from board_tickets_pg_fixtures import Tickets, people_scenario, tickets

__all__ = ["people_scenario", "tickets"]

POLICY = DispatchPolicy(lease_seconds=300, max_attempts=3)
LAPSE = timedelta(seconds=POLICY.lease_seconds + 1)
BEGUN = DispatchEffects(inflight=BoardToolName.ADD_COMMENT)
STATES = BoardDispatchState


class AbandonedError(Exception):
    """The save that queued a dispatch failing before it commits."""


async def accept_in_a_save_that_fails(t: Tickets, ticket: UUID, agent: UUID) -> None:
    async with connection_ctx() as db:
        assert await dispatches.accept(db, new_dispatches(t, ticket, agent)) == 1
        raise AbandonedError


@asynccontextmanager
async def row_locked(t: Tickets, dispatch: UUID) -> AsyncGenerator[None]:
    """Another worker's open transaction holding the row, until the block ends."""
    schema = await t.s.db.fetchval("SELECT current_schema()")
    conninfo = make_conninfo(os.environ["MARACLAW_TEST_POSTGRES_DSN"], options=f"-csearch_path={schema}")
    async with await AsyncConnection[DictRow].connect(conninfo, row_factory=dict_row) as other:
        _ = await other.execute("SELECT id FROM board_agent_dispatches WHERE id = %s FOR UPDATE", (dispatch,))
        try:
            yield
        finally:
            await other.rollback()


async def test_two_saves_of_one_mention_queue_one_dispatch(tickets: Tickets):
    # Given an agent the organization admin mentioned in a ticket's description.
    agent, ticket = await handed(tickets)
    new = new_dispatches(tickets, ticket, agent)

    # When two saves accept the same mention.
    first, second = await accepted(new), await accepted(new)

    # Then one pending dispatch stands for the mentioner, on the description, with nothing run yet.
    assert (first, second) == (1, 0)
    rows = await tickets.s.db.fetchall(
        "SELECT state, attempts, source_id, created_by, agent_id, ticket_id, board_id, tenant_id, effects, "
        "claim_token, finished_at FROM board_agent_dispatches"
    )
    assert rows == [
        {
            "state": "pending",
            "attempts": 0,
            "source_id": ticket,
            "created_by": tickets.id("oa"),
            "agent_id": agent,
            "ticket_id": ticket,
            "board_id": tickets.roadmap,
            "tenant_id": tickets.s.acme,
            "effects": {},
            "claim_token": None,
            "finished_at": None,
        }
    ]


async def test_a_dispatch_is_per_source_and_agent_and_only_an_active_one_blocks_a_repeat(tickets: Tickets):
    # Given two agents mentioned in a description and one of them again in a comment.
    agent, ticket = await handed(tickets)
    (other,) = await agents_of_acme(tickets, 1)
    comment = await add_comment(tickets.s.db, ticket, user=tickets.id("oa"))
    assert await accepted(new_dispatches(tickets, ticket, agent, other)) == 2
    assert await accepted(new_dispatches(tickets, ticket, agent, source=comment)) == 1
    assert await count(tickets) == 3

    # When the description's dispatch of the first agent has finished and its mention is made again.
    await tickets.s.db.execute(
        "UPDATE board_agent_dispatches SET state = 'done', finished_at = now() WHERE source_id = %s AND agent_id = %s",
        (ticket, agent),
    )

    # Then the new mention queues a new dispatch, and a repeat of it queues nothing.
    assert await accepted(new_dispatches(tickets, ticket, agent)) == 1
    assert await accepted(new_dispatches(tickets, ticket, agent)) == 0
    assert await count(tickets) == 4


async def test_accept_runs_in_the_callers_transaction_so_a_save_that_fails_queues_nothing(tickets: Tickets):
    agent, ticket = await handed(tickets)

    with pytest.raises(AbandonedError):
        await accept_in_a_save_that_fails(tickets, ticket, agent)

    assert await count(tickets) == 0


async def test_a_claim_takes_the_oldest_due_row_under_a_new_token_and_lease(tickets: Tickets):
    # Given three queued rows: two due, one not due yet.
    _, ticket = await handed(tickets)
    first, second, third = await agents_of_acme(tickets, 3)
    now = await database_now(tickets)
    older = await dispatch_row(tickets, first, ticket, available_at=now - timedelta(seconds=20), by=tickets.id("oa"))
    newer = await dispatch_row(tickets, second, ticket, available_at=now - timedelta(seconds=10))
    _ = await dispatch_row(tickets, third, ticket, available_at=now + timedelta(minutes=5))

    # When workers claim one after another.
    claimed = await dispatches.claim(POLICY, now=now)
    next_claim = await dispatches.claim(POLICY, now=now)

    # Then each took the oldest row still due, running under its own token and lease, and the third is left alone.
    assert claimed is not None
    assert (claimed.id, claimed.state, claimed.attempts) == (older, STATES.RUNNING, 1)
    assert claimed.claim_token is not None
    assert claimed.lease_expires_at == now + timedelta(seconds=POLICY.lease_seconds)
    assert claimed.created_by == tickets.id("oa")
    assert next_claim is not None
    assert (next_claim.id, next_claim.claim_token != claimed.claim_token) == (newer, True)
    assert await dispatches.claim(POLICY, now=now) is None


async def test_two_workers_on_one_row_have_exactly_one_winner(tickets: Tickets):
    agent, ticket = await handed(tickets)
    only = await dispatch_row(tickets, agent, ticket)
    now = await database_now(tickets) + timedelta(seconds=1)

    claims = await asyncio.gather(dispatches.claim(POLICY, now=now), dispatches.claim(POLICY, now=now))

    assert [claim.id for claim in claims if claim is not None] == [only]
    assert (await row_of(tickets, only))["attempts"] == 1


async def test_a_claim_skips_the_row_another_worker_holds_and_takes_the_next(tickets: Tickets):
    # Given the oldest row locked by another worker's open transaction, and a younger one free.
    _, ticket = await handed(tickets)
    held_agent, free_agent = await agents_of_acme(tickets, 2)
    now = await database_now(tickets)
    held = await dispatch_row(tickets, held_agent, ticket, available_at=now - timedelta(seconds=20))
    free = await dispatch_row(tickets, free_agent, ticket, available_at=now - timedelta(seconds=10))

    # When a worker claims, with a bound so a claim that waits for the lock fails here instead of hanging.
    async with row_locked(tickets, held):
        claimed = await asyncio.wait_for(dispatches.claim(POLICY, now=now), 10)

    # Then it took the free row without waiting for the held one, which is still unclaimed.
    assert claimed is not None
    assert claimed.id == free
    assert (await row_of(tickets, held))["state"] == "pending"


async def test_a_lapsed_lease_is_claimed_again_under_a_new_token_and_not_before(tickets: Tickets):
    agent, ticket = await handed(tickets)
    _ = await dispatch_row(tickets, agent, ticket)
    now = await database_now(tickets) + timedelta(seconds=1)
    first = await dispatches.claim(POLICY, now=now)
    assert first is not None

    assert await dispatches.claim(POLICY, now=now + LAPSE - timedelta(seconds=2)) is None
    second = await dispatches.claim(POLICY, now=now + LAPSE)

    assert second is not None
    assert (second.id, second.attempts, second.state) == (first.id, 2, STATES.RUNNING)
    assert second.claim_token != first.claim_token


async def test_every_write_needs_the_claim_token_so_a_lost_claim_writes_nothing(tickets: Tickets):
    # Given a row whose first claim lapsed and was claimed again by another worker.
    agent, ticket = await handed(tickets)
    _ = await dispatch_row(tickets, agent, ticket)
    now = await database_now(tickets) + timedelta(seconds=1)
    stale = await dispatches.claim(POLICY, now=now)
    assert stale is not None
    later = now + LAPSE
    holder = await dispatches.claim(POLICY, now=later)
    assert holder is not None

    # When the first worker still tries each of its writes.
    answers = [
        await dispatches.begin_effect(stale, BEGUN, now=later),
        await dispatches.save_effects(stale, BEGUN, now=later),
        await dispatches.settle(stale, DispatchSettlement(STATES.DONE), now=later),
        await dispatches.release(stale, now=later),
    ]

    # Then none took hold and the row is as the second worker has it.
    assert answers == [False, False, False, False]
    row = await row_of(tickets, holder.id)
    assert (row["state"], row["claim_token"], row["effects"], row["detail"], row["attempts"]) == (
        "running",
        holder.claim_token,
        {},
        "",
        2,
    )

    # And the holder's own writes do.
    assert await dispatches.begin_effect(holder, BEGUN, now=later) is True
    assert (await row_of(tickets, holder.id))["effects"] == {"inflight": "board_add_comment", "confirmed": []}


async def test_beginning_an_effect_needs_a_live_lease_but_saving_what_was_confirmed_does_not(tickets: Tickets):
    agent, ticket = await handed(tickets)
    _ = await dispatch_row(tickets, agent, ticket)
    now = await database_now(tickets) + timedelta(seconds=1)
    claimed = await dispatches.claim(POLICY, now=now)
    assert claimed is not None
    lapsed = now + LAPSE
    confirmed = DispatchEffects(confirmed=(BoardToolName.ADD_COMMENT,))

    # When its lease lapsed and no other worker has claimed it yet.
    began = await dispatches.begin_effect(claimed, BEGUN, now=lapsed)
    saved = await dispatches.save_effects(claimed, confirmed, now=lapsed)

    # Then a new effect may not begin, but one that already ran is still recorded.
    assert (began, saved) == (False, True)
    assert (await row_of(tickets, claimed.id))["effects"] == {"inflight": None, "confirmed": ["board_add_comment"]}


@pytest.mark.parametrize("state", [STATES.DONE, STATES.SKIPPED, STATES.FAILED])
async def test_a_terminal_settlement_ends_the_row_and_clears_the_claim(tickets: Tickets, state: BoardDispatchState):
    agent, ticket = await handed(tickets)
    _ = await dispatch_row(tickets, agent, ticket)
    now = await database_now(tickets) + timedelta(seconds=1)
    claimed = await dispatches.claim(POLICY, now=now)
    assert claimed is not None

    settled = await dispatches.settle(claimed, DispatchSettlement(state, "x" * 600), now=now)

    assert settled is True
    row = await row_of(tickets, claimed.id)
    assert (row["state"], row["claim_token"], row["lease_expires_at"], row["finished_at"]) == (
        state.value,
        None,
        None,
        now,
    )
    assert row["detail"] == "x" * 500
    assert await dispatches.claim(POLICY, now=now + LAPSE) is None


async def test_a_retry_settlement_returns_the_row_pending_until_its_time(tickets: Tickets):
    agent, ticket = await handed(tickets)
    _ = await dispatch_row(tickets, agent, ticket)
    now = await database_now(tickets) + timedelta(seconds=1)
    claimed = await dispatches.claim(POLICY, now=now)
    assert claimed is not None
    retry_at = now + timedelta(seconds=30)

    assert await dispatches.settle(claimed, DispatchSettlement(STATES.PENDING, "later", retry_at), now=now) is True

    row = await row_of(tickets, claimed.id)
    assert (row["state"], row["claim_token"], row["finished_at"], row["attempts"], row["available_at"]) == (
        "pending",
        None,
        None,
        1,
        retry_at,
    )
    assert await dispatches.claim(POLICY, now=retry_at - timedelta(seconds=1)) is None
    again = await dispatches.claim(POLICY, now=retry_at)
    assert again is not None
    assert again.attempts == 2


async def test_a_release_hands_the_row_back_with_the_attempt_refunded_and_the_effects_kept(tickets: Tickets):
    agent, ticket = await handed(tickets)
    _ = await dispatch_row(tickets, agent, ticket)
    now = await database_now(tickets) + timedelta(seconds=1)
    claimed = await dispatches.claim(POLICY, now=now)
    assert claimed is not None
    assert await dispatches.begin_effect(claimed, BEGUN, now=now) is True

    assert await dispatches.release(claimed, now=now) is True

    row = await row_of(tickets, claimed.id)
    assert (row["state"], row["attempts"], row["claim_token"], row["lease_expires_at"], row["available_at"]) == (
        "pending",
        0,
        None,
        None,
        now,
    )
    assert row["effects"] == {"inflight": "board_add_comment", "confirmed": []}
    assert await dispatches.release(claimed, now=now) is False


async def test_rows_out_of_attempts_are_failed_with_the_detail_their_effects_call_for_and_never_claimed(
    tickets: Tickets,
):
    # Given rows out of attempts that no worker holds (pending, or lapsed with nothing written, a write refused, a write
    # begun or a write confirmed), one out of attempts that a worker still holds, and one with attempts left.
    _, ticket = await handed(tickets)
    pending, empty, cleared, begun, confirmed, held, fresh = await agents_of_acme(tickets, 7)
    before = await database_now(tickets)

    async def lapsed(agent: UUID, effects: dict[str, object]) -> UUID:
        return await dispatch_row(
            tickets,
            agent,
            ticket,
            attempts=3,
            state="running",
            claim_token=uuid4(),
            lease_expires_at=before - timedelta(minutes=1),
            effects=json.dumps(effects),
        )

    unfinished_rows = [
        await dispatch_row(tickets, pending, ticket, attempts=3),
        await lapsed(empty, {}),
        await lapsed(cleared, {"inflight": None, "confirmed": []}),
    ]
    begun_rows = [
        await lapsed(begun, {"inflight": "board_add_comment", "confirmed": []}),
        await lapsed(confirmed, {"inflight": None, "confirmed": ["board_move_ticket"]}),
    ]
    holding = await dispatch_row(
        tickets,
        held,
        ticket,
        attempts=3,
        state="running",
        claim_token=uuid4(),
        lease_expires_at=before + timedelta(hours=1),
    )
    waiting = await dispatch_row(tickets, fresh, ticket, attempts=1)
    now = await database_now(tickets)

    # When workers claim, then the rows out of attempts are failed.
    claimed = await dispatches.claim(POLICY, now=now)
    nothing_else = await dispatches.claim(POLICY, now=now)
    failed = await dispatches.fail_exhausted(POLICY, unfinished="Did not finish", may_have_run="May have run", now=now)

    # Then only the row with attempts left was claimed, and exactly the five rows no worker holds were failed: a row
    # whose run began or confirmed a write says it may have run, the others that they did not finish.
    assert claimed is not None
    assert (claimed.id, nothing_else) == (waiting, None)
    assert {row.id for row in failed} == {*unfinished_rows, *begun_rows}
    assert {row.state for row in failed} == {STATES.FAILED}
    expected = dict.fromkeys(unfinished_rows, "Did not finish") | dict.fromkeys(begun_rows, "May have run")
    for dispatch, detail in expected.items():
        row = await row_of(tickets, dispatch)
        assert (row["state"], row["detail"], row["claim_token"], row["lease_expires_at"], row["finished_at"]) == (
            "failed",
            detail,
            None,
            None,
            now,
        )
    assert (await row_of(tickets, begun_rows[0]))["effects"] == {"inflight": "board_add_comment", "confirmed": []}
    assert (await row_of(tickets, holding))["state"] == "running"


async def test_the_daily_count_is_the_older_rows_of_the_agent_that_were_not_skipped_inside_the_window(tickets: Tickets):
    # Given an agent's rows: four that count, and one each that is skipped, outside the window, another agent's, or younger.
    agent, ticket = await handed(tickets)
    (other,) = await agents_of_acme(tickets, 1)
    first_comment = await add_comment(tickets.s.db, ticket, user=tickets.id("oa"))
    second_comment = await add_comment(tickets.s.db, ticket, user=tickets.id("oa"))
    now = await database_now(tickets)
    hour = timedelta(hours=1)
    subject = await dispatch_row(tickets, agent, ticket, created_at=now - hour)
    for state in ("done", "failed"):
        _ = await dispatch_row(tickets, agent, ticket, created_at=now - 2 * hour, state=state, finished_at=now)
    _ = await dispatch_row(
        tickets,
        agent,
        ticket,
        created_at=now - 2 * hour,
        state="running",
        source=second_comment,
        claim_token=uuid4(),
        lease_expires_at=now + hour,
    )
    _ = await dispatch_row(tickets, agent, ticket, created_at=now - 2 * hour, state="pending", source=first_comment)
    _ = await dispatch_row(tickets, agent, ticket, created_at=now - 2 * hour, state="skipped", finished_at=now)
    _ = await dispatch_row(tickets, agent, ticket, created_at=now - 25 * hour, state="done", finished_at=now)
    _ = await dispatch_row(tickets, other, ticket, created_at=now - 2 * hour, state="done", finished_at=now)
    _ = await dispatch_row(tickets, agent, ticket, created_at=now, state="done", finished_at=now)
    record = await dispatches.get(subject)
    assert record is not None

    counted = await dispatches.count_before(record, since=now - 24 * hour)

    assert counted == 4
