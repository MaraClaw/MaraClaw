"""What a ticket or comment write holds while it waits, on real PostgreSQL: the board row held by a write until it
commits, and the organization and the people a write names locked before that row, so that a company move racing it
cannot deadlock with it.
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Literal
from uuid import UUID, uuid4

import anyio
import pytest
from httpx import Response

from app.core.domain.boards import MAX_TICKETS_PER_BOARD
from app.dao.board_dao import board_comment_dao, board_dao, board_ticket_dao
from app.dao.user_dao import user_dao
from app.db.connection import DbConnection
from app.db.errors import LockNotAvailableError
from app.db.session import connection_ctx
from board_tickets_pg_fixtures import Tickets, add_caller_on_board, detail, people_scenario, sleeps, tickets

__all__ = ["people_scenario", "sleeps", "tickets"]

Writer = Callable[[Tickets, UUID], Coroutine[object, object, Response]]
Row = Literal["board", "tenant", "user"]


class Hold:
    """Stops a request at the start of a call until the test lets it go, so the test can look at what it holds."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    def before[**P, R](
        self, monkeypatch: pytest.MonkeyPatch, owner: object, name: str, real: Callable[P, Awaitable[R]]
    ) -> None:
        """Make ``owner.name`` wait for ``release`` before it runs; ``real`` is the call it was."""

        async def held(*args: P.args, **kwargs: P.kwargs) -> R:
            self.reached.set()
            await self.release.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(owner, name, held)

    async def wait_reached(self) -> None:
        async with asyncio.timeout(10):
            await self.reached.wait()


async def holds(db: DbConnection, row: Row, key: UUID) -> bool:
    """Whether another session holds the row, which this session's ``FOR UPDATE NOWAIT`` cannot take."""
    statements: dict[Row, str] = {
        "board": "SELECT 1 FROM boards WHERE id = %(id)s FOR UPDATE NOWAIT",
        "tenant": "SELECT 1 FROM tenants WHERE id = %(id)s FOR UPDATE NOWAIT",
        "user": "SELECT 1 FROM users WHERE id = %(id)s FOR UPDATE NOWAIT",
    }
    try:
        _ = await db.fetchone(statements[row], {"id": key})
    except LockNotAvailableError:
        return True
    return False


async def wait_for_a_waiter(t: Tickets) -> None:
    """Return once some session of the database waits for a lock that another holds."""
    async with asyncio.timeout(10):
        while not await t.s.db.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND cardinality(pg_blocking_pids(pid)) > 0"
        ):
            await anyio.lowlevel.checkpoint()


async def create_ticket_naming(t: Tickets, person: UUID) -> Response:
    return await t.create("oa", assignee_id=person, mentions=[{"kind": "user", "id": str(person)}])


async def create_comment_naming(t: Tickets, person: UUID) -> Response:
    ticket = await t.seed(author=t.id("oa"))
    body = {"id": str(uuid4()), "body": "Hi", "mentions": [{"kind": "user", "id": str(person)}]}
    return await t.call("oa", "POST", f"/boards/{t.roadmap}/tickets/{ticket}/comments", body)


@pytest.mark.parametrize("kind", ["ticket", "comment"])
async def test_a_write_naming_a_person_holds_the_organization_that_person_and_the_board_row_until_it_commits(
    tickets: Tickets, monkeypatch: pytest.MonkeyPatch, kind: str
):
    # Given a write that names a board member, stopped just before it writes its row.
    s, hold = tickets.s, Hold()
    person = await add_caller_on_board(tickets, "Named")
    if kind == "ticket":
        hold.before(monkeypatch, board_ticket_dao, "insert", board_ticket_dao.insert)
        request = asyncio.create_task(create_ticket_naming(tickets, person))
    else:
        hold.before(monkeypatch, board_comment_dao, "insert", board_comment_dao.insert)
        request = asyncio.create_task(create_comment_naming(tickets, person))
    await hold.wait_reached()

    # When another session tries to take each of the rows the write may hold.
    try:
        seen = {
            "board": await holds(s.db, "board", s.roadmap),
            "organization": await holds(s.db, "tenant", s.acme),
            "named": await holds(s.db, "user", person),
            "writer": await holds(s.db, "user", tickets.id("oa")),
            "unnamed": await holds(s.db, "user", tickets.id("plain")),
        }
    finally:
        hold.release.set()
    response = await request

    # Then it holds the board row, the organization and the people it names, and nobody else.
    assert seen == {"board": True, "organization": True, "named": True, "writer": True, "unnamed": False}
    assert response.status_code == 201, response.json()


async def test_a_move_holds_the_board_row_and_takes_no_organization_or_person_lock(
    tickets: Tickets, monkeypatch: pytest.MonkeyPatch
):
    # Given a move stopped after it took the board row.
    s, hold = tickets.s, Hold()
    ticket = await tickets.seed()
    hold.before(monkeypatch, board_ticket_dao, "placement", board_ticket_dao.placement)
    request = asyncio.create_task(tickets.move("bm", ticket, tickets.doing))
    await hold.wait_reached()

    # When another session tries to take the rows a write may hold.
    try:
        seen = {
            "board": await holds(s.db, "board", s.roadmap),
            "organization": await holds(s.db, "tenant", s.acme),
            "mover": await holds(s.db, "user", tickets.id("bm")),
        }
    finally:
        hold.release.set()
    response = await request

    # Then only the board row is held: a move names nobody, so it takes no lock a transfer asks for.
    assert seen == {"board": True, "organization": False, "mover": False}
    assert response.status_code == 200, response.json()


@pytest.mark.parametrize("write", [create_ticket_naming, create_comment_naming], ids=["ticket", "comment"])
async def test_a_company_move_racing_a_write_that_names_the_person_leaves_no_row_of_the_old_company(
    tickets: Tickets, monkeypatch: pytest.MonkeyPatch, write: Writer
):
    # Given a board member, and a write naming them that is held just before it takes the board row.
    s, hold = tickets.s, Hold()
    person = await add_caller_on_board(tickets, "Mover")
    hold.before(monkeypatch, board_dao, "bump_version", board_dao.bump_version)
    request = asyncio.create_task(write(tickets, person))
    await hold.wait_reached()
    leaving = await user_dao.get(person)
    assert leaving is not None
    started: list[int] = []

    async def transfer() -> None:
        async with connection_ctx() as db:
            started.append(db.raw.info.backend_pid)
            _ = await user_dao.update(db_obj=leaving, obj_in={"tenant_id": s.other})

    moving = asyncio.create_task(transfer())

    # When the transfer has queued behind the locks the write took first, the write is let go.
    try:
        async with asyncio.timeout(10):
            while not started or not await s.db.fetchval(
                "SELECT cardinality(pg_blocking_pids(%(pid)s))", {"pid": started[0]}
            ):
                await anyio.lowlevel.checkpoint()
    finally:
        hold.release.set()
    response, _ = await asyncio.gather(request, moving)

    # Then the write committed first, the transfer then released the person, and neither was a deadlock victim.
    assert response.status_code == 201, response.json()
    rows = await s.db.fetchall(
        "SELECT 'member' AS what FROM board_members WHERE user_id = %(user)s "
        "UNION ALL SELECT 'assignee' FROM board_tickets WHERE assignee_id = %(user)s "
        "UNION ALL SELECT 'mention' FROM board_mentions WHERE target_kind = 'user' AND target_id = %(user)s",
        {"user": person},
    )
    assert rows == []
    assert await s.db.fetchval("SELECT tenant_id FROM users WHERE id = %(user)s", {"user": person}) == s.other


async def test_a_mover_holds_the_board_row_until_it_commits_so_the_next_mover_waits_and_needs_no_retry(
    tickets: Tickets, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
):
    # Given two tickets that are both to go to the top of Doing, the first held once it has taken the board row.
    first_ticket, second_ticket = await tickets.seed(), await tickets.seed()
    hold = Hold()
    hold.before(monkeypatch, board_ticket_dao, "placement", board_ticket_dao.placement)
    first = asyncio.create_task(tickets.move("bm", first_ticket, tickets.doing))
    await hold.wait_reached()

    # When the second mover has queued behind the board row, the first is let go.
    second = asyncio.create_task(tickets.move("bm", second_ticket, tickets.doing))
    try:
        await wait_for_a_waiter(tickets)
    finally:
        hold.release.set()
    responses = await asyncio.gather(first, second)

    # Then both moved, the second after the first into the same gap, and neither had to try again.
    assert [response.status_code for response in responses] == [200, 200]
    assert await tickets.order(tickets.doing) == [second_ticket, first_ticket]
    assert (sleeps, await tickets.duplicate_places()) == ([], 0)


async def test_two_creates_racing_for_the_last_place_of_a_board_make_one_ticket_and_one_typed_409(tickets: Tickets):
    # Given a board one ticket short of its limit.
    await tickets.fill(MAX_TICKETS_PER_BOARD - 1)
    before = await tickets.version()

    # When two people create a ticket at the same moment.
    first, second = await asyncio.gather(tickets.create("bm"), tickets.create("oa"))

    # Then one took the last place and the other is the typed 409, and the board moved once.
    refused = first if first.status_code == 409 else second
    assert sorted([first.status_code, second.status_code]) == [201, 409]
    assert detail(refused)["code"] == "ticket_limit_reached"
    assert (await tickets.count("board_tickets"), await tickets.version()) == (MAX_TICKETS_PER_BOARD, before + 1)


async def test_twenty_creates_after_the_same_ticket_all_land_in_places_of_their_own(
    tickets: Tickets, sleeps: list[float]
):
    # Given two tickets with a gap between them.
    top = await tickets.seed(position="a0")
    bottom = await tickets.seed(position="a1")
    before = await tickets.version()

    # When twenty tickets are created at the same moment, each right after the first.
    responses = await asyncio.gather(*(tickets.create("bm", after_id=top) for _ in range(20)))

    # Then all are 201s, each has a key of its own between the two, and none had to try again.
    assert [response.status_code for response in responses] == [201] * 20
    order = await tickets.order()
    assert (order[0], order[-1], len(order)) == (top, bottom, 22)
    assert len(set(await tickets.positions())) == 22
    assert (await tickets.version(), await tickets.duplicate_places(), sleeps) == (before + 20, 0, [])
