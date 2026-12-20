"""One pass of the board dispatch worker on real PostgreSQL: it fails what is out of attempts, then works one dispatch."""

from datetime import datetime

import pytest

from app.core.json_types import str_from_row
from app.services import board_dispatch_worker as worker
from app.services.board_dispatch import process_dispatch
from app.services.board_dispatch_settlement import RUN_FAILED
from board_dispatch_fixtures import agents_of_acme, dispatch_row, row_of
from board_dispatch_service_fixtures import ScriptedAgent, notices, queued, soon
from board_tickets_pg_fixtures import Tickets, people_scenario, tickets

__all__ = ["people_scenario", "tickets"]


def serve_with(monkeypatch: pytest.MonkeyPatch, model: ScriptedAgent, now: datetime) -> None:
    monkeypatch.setattr(worker, "process_dispatch", lambda claim: process_dispatch(claim, model.deps(now)))
    monkeypatch.setattr(worker, "utc_now", lambda: now)


async def test_a_pass_works_one_dispatch_and_an_idle_pass_does_nothing(
    tickets: Tickets, monkeypatch: pytest.MonkeyPatch
):
    # Given two queued dispatches and a model that finishes whatever it is given.
    first, second = await queued(tickets), await queued(tickets)
    model = ScriptedAgent(tickets.id("oa"))
    serve_with(monkeypatch, model, await soon(tickets))

    # When the worker passes once, twice and a third time.
    await worker.run_pass()
    after_one = sorted(
        [
            str_from_row((await row_of(tickets, first.dispatch))["state"]),
            str_from_row((await row_of(tickets, second.dispatch))["state"]),
        ]
    )
    await worker.run_pass()
    await worker.run_pass()

    # Then the first pass took exactly one, the second the other, and the third found nothing.
    assert after_one == ["done", "pending"]
    assert len(model.tasks) == 2
    assert [(await row_of(tickets, q.dispatch))["state"] for q in (first, second)] == ["done", "done"]


async def test_a_draining_worker_claims_nothing(tickets: Tickets, monkeypatch: pytest.MonkeyPatch):
    q = await queued(tickets)
    model = ScriptedAgent(tickets.id("oa"))
    serve_with(monkeypatch, model, await soon(tickets))

    await worker.run_pass(lambda: True)

    assert model.tasks == []
    assert (await row_of(tickets, q.dispatch))["state"] == "pending"


async def test_a_pass_fails_what_is_out_of_attempts_before_it_claims(tickets: Tickets, monkeypatch: pytest.MonkeyPatch):
    # Given a dispatch out of attempts and a fresh one.
    (spent_agent,) = await agents_of_acme(tickets, 1)
    spent = await dispatch_row(tickets, spent_agent, await tickets.seed(), attempts=3, by=tickets.id("oa"))
    fresh = await queued(tickets)
    model = ScriptedAgent(tickets.id("oa"))
    serve_with(monkeypatch, model, await soon(tickets))

    # When the worker passes once.
    await worker.run_pass()

    # Then the spent one failed with its one notice and the fresh one was worked in the same pass.
    assert (await row_of(tickets, spent))["state"] == "failed"
    assert (await row_of(tickets, fresh.dispatch))["state"] == "done"
    assert len(model.tasks) == 1
    assert [(notice["ref_id"], notice["body"]) for notice in await notices(tickets, "oa")] == [(spent, RUN_FAILED)]
