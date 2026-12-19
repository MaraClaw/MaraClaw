"""Board people on real PostgreSQL: the locks a person's attachment takes and the race they close, the 200 limit and the
last-seat race, assignments cleared on removal, the admin set, who is eligible, the literal search and the keyset pages."""

import asyncio
import importlib
from collections.abc import Sequence
from typing import Final
from urllib.parse import urlencode
from uuid import UUID

import anyio
import pytest

from app.core.domain.boards import MAX_MEMBERS_PER_BOARD, BoardRole
from app.core.json_types import int_from_row, uuid_from_row
from app.dao.board_dao import board_member_dao
from app.dao.user_dao import user_dao
from app.db.connection import DbConnection
from app.db.errors import LockNotAvailableError
from app.db.session import connection_ctx
from board_members_pg_fixtures import PeopleScenario, people_scenario
from board_page_fixtures import add_column, add_member, add_ticket

__all__ = ["people_scenario"]

# One literal statement per table: a person's row and the organization's row, each taken for update without waiting.
LOCK_PROBES: Final = (
    ("tenants", "SELECT id FROM tenants WHERE id = %(id)s FOR UPDATE NOWAIT"),
    ("users", "SELECT id FROM users WHERE id = %(id)s FOR UPDATE NOWAIT"),
)


class Pause:
    """Holds ``board_member_dao.add`` just before it writes, so a test can act while the request holds all its locks."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        real_add = board_member_dao.add

        async def paused(board_id: UUID, tenant_id: UUID, user_id: UUID, role: BoardRole) -> bool:
            self.reached.set()
            await self.release.wait()
            return await real_add(board_id, tenant_id, user_id, role)

        monkeypatch.setattr(board_member_dao, "add", paused)

    async def wait_reached(self) -> None:
        async with asyncio.timeout(10):
            await self.reached.wait()


async def walk(s: PeopleScenario, who: str, path: str) -> list[UUID]:
    """Every id of a paged route, read page after page from the top."""
    ids: list[UUID] = []
    cursor: object = None
    while True:
        separator = "&" if "?" in path else "?"
        body = (await s.call(who, "GET", path + ("" if cursor is None else f"{separator}cursor={cursor}"))).json()
        ids += [UUID(item["user_id"]) for item in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            return ids


async def wait_for_waiter(s: PeopleScenario, holder_pid: int) -> None:
    """Return once some session waits for a lock that the session ``holder_pid`` holds."""
    async with asyncio.timeout(10):
        while not await s.db.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE %(pid)s = ANY(pg_blocking_pids(pid))", {"pid": holder_pid}
        ):
            await anyio.lowlevel.checkpoint()


async def test_adding_a_person_holds_a_shared_lock_on_their_row_and_the_organization_row_until_it_commits(
    people_scenario: PeopleScenario, monkeypatch: pytest.MonkeyPatch
):
    # Given an add that has taken all its locks and is held just before it writes.
    s = people_scenario
    plain = s.id("plain")
    pause = Pause(monkeypatch)
    request = asyncio.create_task(s.call("oa", "POST", f"/boards/{s.roadmap}/members", {"user_id": str(plain)}))
    await pause.wait_reached()

    # When another session tries to take the organization row and then the person's row for update.
    keys = {"tenants": s.acme, "users": plain}
    for table, sql in LOCK_PROBES:
        with pytest.raises(LockNotAvailableError):
            _ = await s.db.fetchone(sql, {"id": keys[table]})

    # Then both are locked, the person's only with a shared lock, so another shared lock on it is still granted.
    shared = await s.db.fetchone("SELECT id FROM users WHERE id = %(id)s FOR KEY SHARE NOWAIT", {"id": plain})
    assert shared is not None

    # And the locks go with the commit.
    pause.release.set()
    response = await request
    assert response.status_code == 201
    for table, sql in LOCK_PROBES:
        assert await s.db.fetchone(sql, {"id": keys[table]}) is not None


async def test_a_transfer_racing_a_member_add_ends_with_no_board_row_of_the_company_the_person_left(
    people_scenario: PeopleScenario, monkeypatch: pytest.MonkeyPatch
):
    # Given an add held just before it writes, and a person about to be transferred to the other company.
    s = people_scenario
    plain = s.id("plain")
    pause = Pause(monkeypatch)
    request = asyncio.create_task(s.call("oa", "POST", f"/boards/{s.roadmap}/members", {"user_id": str(plain)}))
    await pause.wait_reached()
    moving = await user_dao.get(plain)
    assert moving is not None
    started: list[int] = []

    async def transfer() -> None:
        async with connection_ctx() as db:
            started.append(db.raw.info.backend_pid)
            _ = await user_dao.update(db_obj=moving, obj_in={"tenant_id": s.other})

    leaving = asyncio.create_task(transfer())

    # When the transfer has queued behind the add's locks, the add is let go.
    async with asyncio.timeout(10):
        while not started or not await s.db.fetchval(
            "SELECT cardinality(pg_blocking_pids(%(pid)s))", {"pid": started[0]}
        ):
            await anyio.lowlevel.checkpoint()
    pause.release.set()
    response, _ = await asyncio.gather(request, leaving)

    # Then the add committed first and the transfer then released the person: no row of the old company is left.
    assert response.status_code == 201
    rows = await s.db.fetchall("SELECT board_id FROM board_members WHERE user_id = %(user)s", {"user": plain})
    assert rows == []
    assert await s.db.fetchval("SELECT tenant_id FROM users WHERE id = %(user)s", {"user": plain}) == s.other


async def test_two_adds_racing_for_the_last_seat_give_one_201_and_one_409(people_scenario: PeopleScenario):
    # Given a board holding 199 people.
    s = people_scenario
    _ = await s.crowd(MAX_MEMBERS_PER_BOARD - 3, board=s.roadmap)
    path = f"/boards/{s.roadmap}/members"

    # When two org admins add two different people at the same moment.
    responses = await asyncio.gather(
        s.call("oa", "POST", path, {"user_id": str(s.id("plain"))}),
        s.call("oa2", "POST", path, {"user_id": str(s.id("plain2"))}),
    )

    # Then one took the last seat, the other was told the limit, and the board holds exactly 200.
    assert sorted(response.status_code for response in responses) == [201, 409]
    detail = next(response for response in responses if response.status_code == 409).json()["detail"]
    assert (detail["code"], detail["limit"]) == ("board_member_limit_reached", MAX_MEMBERS_PER_BOARD)
    assert len(await s.roles()) == MAX_MEMBERS_PER_BOARD


async def test_the_limit_counts_admins_and_members_together_on_real_rows(people_scenario: PeopleScenario):
    # Given a board holding 200 people, 101 of them admins.
    s = people_scenario
    _ = await s.crowd(100, board=s.roadmap, role="admin", name="Admin")
    _ = await s.crowd(MAX_MEMBERS_PER_BOARD - 102, board=s.roadmap, name="Member")
    assert len(await s.roles()) == MAX_MEMBERS_PER_BOARD
    plain, bm = str(s.id("plain")), str(s.id("bm"))

    # When a new person is added, the admin set lists a new person, then a person already on the board twice over.
    refused_add = await s.call("oa", "POST", f"/boards/{s.roadmap}/members", {"user_id": plain})
    refused_set = await s.call("oa", "PUT", f"/boards/{s.roadmap}/admins", {"user_ids": [plain]})
    allowed_set = await s.call("oa", "PUT", f"/boards/{s.roadmap}/admins", {"user_ids": [bm]})
    repeated = await s.call("oa", "POST", f"/boards/{s.roadmap}/members", {"user_id": bm})

    # Then the first two are the typed 409, and the others work because nobody new takes a seat.
    assert [(r.status_code, r.json()["detail"]["code"]) for r in (refused_add, refused_set)] == [
        (409, "board_member_limit_reached")
    ] * 2
    assert (allowed_set.status_code, repeated.status_code) == (200, 200)
    assert len(await s.roles()) == MAX_MEMBERS_PER_BOARD
    assert s.id("plain") not in await s.roles()


async def test_removing_a_member_clears_their_assignments_on_this_board_only_and_bumps_the_versions(
    people_scenario: PeopleScenario,
):
    # Given bm assigned on Roadmap and on Ops, and ba assigned on Roadmap.
    s = people_scenario
    bm, ba = s.id("bm"), s.id("ba")
    todo = await add_column(s.db, s.roadmap, "Todo", "a0")
    mine = await add_ticket(s.db, todo, "a0", assignee=bm)
    kept = await add_ticket(s.db, todo, "a1", assignee=ba)
    elsewhere = await add_ticket(s.db, await add_column(s.db, s.ops, "Todo", "a0"), "a0", assignee=bm)
    version, ops_version = await s.version(), await s.version(s.ops)

    # When bm is removed from Roadmap.
    response = await s.call("oa", "DELETE", f"/boards/{s.roadmap}/members/{bm}")

    # Then their Roadmap ticket is unassigned, the others are untouched, and the board's version moved once.
    found = await s.db.fetchall("SELECT id, assignee_id, version FROM board_tickets")
    held = {uuid_from_row(row["id"]): (row["assignee_id"], int_from_row(row["version"])) for row in found}
    assert response.status_code == 204
    assert (held[mine], held[kept], held[elsewhere]) == ((None, 1), (ba, 1), (bm, 1))
    assert (await s.version(), await s.version(s.ops)) == (version + 1, ops_version)
    assert bm not in await s.roles()
    [row] = await s.audited("board.member_remove")
    assert (row["actor_id"], row["target_id"], row["tenant_id"]) == (s.id("oa"), s.roadmap, s.acme)
    assert row["changes"] == {
        "user_id": {"before": str(bm), "after": None},
        "role": {"before": "member", "after": None},
    }


async def test_the_admin_set_replaces_the_admins_on_real_rows_keeps_the_demoted_on_the_board_and_audits_it(
    people_scenario: PeopleScenario,
):
    # Given ba as the admin of Roadmap and bm as a member.
    s = people_scenario
    ba, bm, plain = s.id("ba"), s.id("bm"), s.id("plain")
    version = await s.version()

    # When the org admin sets the admins to bm and plain (bm listed twice).
    response = await s.call("oa", "PUT", f"/boards/{s.roadmap}/admins", {"user_ids": [str(bm), str(plain), str(bm)]})

    # Then those two administer it, ba is a member still on the board, and the version moved once.
    assert response.status_code == 200
    assert sorted(item["display_name"] for item in response.json()["items"]) == ["bm", "plain"]
    assert await s.roles() == {ba: "member", bm: "admin", plain: "admin"}
    assert await s.version() == version + 1
    [row] = await s.audited("board.admin_set")
    assert (row["actor_id"], row["target_id"], row["tenant_id"]) == (s.id("oa"), s.roadmap, s.acme)
    assert row["changes"] == {"admins": {"before": [str(ba)], "after": sorted([str(bm), str(plain)])}}

    # And a person who administers a board still cannot set its admins.
    refused = await s.call("bm", "PUT", f"/boards/{s.roadmap}/admins", {"user_ids": []})
    assert refused.status_code == 403
    assert await s.roles() == {ba: "member", bm: "admin", plain: "admin"}


async def test_candidates_and_adds_apply_the_same_eligibility_to_real_rows(people_scenario: PeopleScenario):
    # Given people who may join and people who may not: by their user row, their identity row and their company.
    s = people_scenario
    fine = await s.add_person("Fine", email="fine@acme.test")
    bare = await s.add_person("Bare")
    agent = await s.add_person("Agent Admin", email="agent@acme.test", role="agent_admin")
    refused = {
        "inactive user": await s.add_person("Gone", email="gone@acme.test", active=False),
        "inactive identity": await s.add_person("Locked", email="locked@acme.test", identity_active=False),
        "platform admin identity": await s.add_person("Flagged", email="flag@acme.test", platform_admin=True),
        "platform admin role": await s.add_person("Rolled", email="rolled@acme.test", role="platform_admin"),
        "org admin": await s.add_person("Boss", email="boss@acme.test", role="org_admin"),
        "other company": await s.add_person("Foreign", email="foreign@other.test", tenant=s.other),
    }

    # When a board admin lists the candidates.
    body = (await s.call("ba", "GET", f"/boards/{s.roadmap}/member-candidates?limit=100")).json()

    # Then exactly the people who may join are listed.
    assert sorted(item["display_name"] for item in body["items"]) == ["Agent Admin", "Bare", "Fine", "plain", "plain2"]

    # And adding each of the others is the typed 422, while each person listed can be added.
    for who, user in refused.items():
        response = await s.call("oa", "POST", f"/boards/{s.roadmap}/members", {"user_id": str(user)})
        assert (response.status_code, response.json()["detail"]["code"]) == (422, "invalid_board_user"), who
    for user in (fine, bare, agent):
        assert (await s.call("oa", "POST", f"/boards/{s.roadmap}/members", {"user_id": str(user)})).status_code == 201


@pytest.mark.parametrize(
    ("q", "names"),
    [
        ("%", ["100% Done"]),
        ("_", ["Mail", "a_b"]),
        ("a_b", ["a_b"]),
        ("\\", ["Back\\slash"]),
        ("under_score", ["Mail"]),
        ("100%", ["100% Done"]),
        ("DONE", ["100% Done"]),
        ("PCT@acme", ["100% Done"]),
    ],
)
async def test_the_candidate_search_matches_percent_underscore_and_backslash_literally(
    people_scenario: PeopleScenario, q: str, names: list[str]
):
    # Given people whose names and emails hold the characters a LIKE pattern treats as wildcards.
    s = people_scenario
    _ = await s.add_person("100% Done", email="pct@acme.test")
    _ = await s.add_person("a_b")
    _ = await s.add_person("axb")
    _ = await s.add_person("Back\\slash")
    _ = await s.add_person("Mail", email="under_score@acme.test")

    # When the candidates are searched for one of them.
    response = await s.call("oa", "GET", f"/boards/{s.roadmap}/member-candidates?" + urlencode({"q": q}))

    # Then only the people who hold that exact text are listed.
    assert sorted(item["display_name"] for item in response.json()["items"]) == names


async def test_equal_names_neither_repeat_nor_vanish_across_page_boundaries(people_scenario: PeopleScenario):
    # Given seven people named alike on the board and seven who could join, beside the others.
    s = people_scenario
    on_board = [await s.add_person("Twin") for _ in range(7)]
    for user in on_board:
        await add_member(s.db, s.roadmap, user)
    could_join = [await s.add_person("Twin") for _ in range(7)]

    # When both views are walked three at a time.
    members = await walk(s, "oa", f"/boards/{s.roadmap}/members?limit=3")
    candidates = await walk(s, "oa", f"/boards/{s.roadmap}/member-candidates?limit=3")

    # Then every person is listed once, and the twins come in id order.
    assert len(members) == len(set(members)) == 9
    assert len(candidates) == len(set(candidates))
    assert set(on_board) <= set(members)
    assert set(could_join) <= set(candidates)
    assert not set(members) & set(candidates)
    assert [user for user in members if user in on_board] == sorted(on_board)
    assert [user for user in candidates if user in could_join] == sorted(could_join)


async def test_the_member_list_reads_the_email_avatar_and_active_state_of_each_person_from_real_rows(
    people_scenario: PeopleScenario,
):
    # Given a person without an identity, one deactivated, one whose identity is deactivated, and an avatar.
    s = people_scenario
    for user in (
        await s.add_person("Bare"),
        await s.add_person("Gone", email="gone@acme.test", active=False),
        await s.add_person("Locked", email="locked@acme.test", identity_active=False),
    ):
        await add_member(s.db, s.roadmap, user)
    await s.db.execute("UPDATE users SET avatar_url = %s WHERE id = %s", ("https://cdn.test/bm.png", s.id("bm")))

    # When the people of the board are listed.
    response = await s.call("bm", "GET", f"/boards/{s.roadmap}/members")

    # Then each item carries its email, avatar, role and whether the person can act now.
    items = {item["display_name"]: item for item in response.json()["items"]}
    assert set(items) == {"Bare", "Gone", "Locked", "ba", "bm"}
    assert [(items[name]["email"], items[name]["is_active"]) for name in ("Bare", "Gone", "Locked")] == [
        (None, True),
        ("gone@acme.test", False),
        ("locked@acme.test", False),
    ]
    assert (items["ba"]["role"], items["ba"]["email"]) == ("admin", f"ba@{s.acme.hex[:6]}.test")
    assert (items["bm"]["role"], items["bm"]["avatar_url"]) == ("member", "https://cdn.test/bm.png")


async def test_a_board_admin_demoted_while_their_add_waits_is_refused_once_the_demotion_commits(
    people_scenario: PeopleScenario, monkeypatch: pytest.MonkeyPatch
):
    # Given an org admin's admin set held after it demoted ba and before it commits, so it still holds the organization.
    s = people_scenario
    ba, bm, plain = s.id("ba"), s.id("bm"), s.id("plain")
    version = await s.version()
    reached, release = asyncio.Event(), asyncio.Event()
    holders: list[int] = []
    real_set_admins = board_member_dao.set_admins

    async def held(board_id: UUID, tenant_id: UUID, admin_ids: Sequence[UUID]) -> None:
        await real_set_admins(board_id, tenant_id, admin_ids)
        async with connection_ctx() as db:
            holders.append(db.raw.info.backend_pid)
        reached.set()
        await release.wait()

    monkeypatch.setattr(board_member_dao, "set_admins", held)
    demotion = asyncio.create_task(s.call("oa", "PUT", f"/boards/{s.roadmap}/admins", {"user_ids": [str(bm)]}))
    async with asyncio.timeout(10):
        await reached.wait()

    # When ba, still an admin as far as the committed rows say, adds a person and queues behind the organization lock.
    adding = asyncio.create_task(s.call("ba", "POST", f"/boards/{s.roadmap}/members", {"user_id": str(plain)}))
    await wait_for_waiter(s, holders[0])
    release.set()
    demoted, refused = await asyncio.gather(demotion, adding)

    # Then the demotion committed, ba's add was settled again under the lock and refused, and nobody was added.
    assert demoted.status_code == 200
    assert (refused.status_code, refused.json()["detail"]) == (403, "Board administrator required")
    assert await s.roles() == {ba: "member", bm: "admin"}
    assert await s.version() == version + 1


async def test_a_member_add_queued_behind_a_transfer_is_refused_once_the_person_has_left(
    people_scenario: PeopleScenario, monkeypatch: pytest.MonkeyPatch
):
    # Given a transfer of plain to the other company, held after it released their board rows, holding both companies.
    s = people_scenario
    plain = s.id("plain")
    moving = await user_dao.get(plain)
    assert moving is not None
    reached, release = asyncio.Event(), asyncio.Event()
    holders: list[int] = []
    users = importlib.import_module("app.dao.user_dao")
    real_release = users.release_user_from_boards

    async def held(db: DbConnection, user_id: UUID, tenant_id: UUID) -> None:
        await real_release(db, user_id, tenant_id)
        holders.append(db.raw.info.backend_pid)
        reached.set()
        await release.wait()

    monkeypatch.setattr(users, "release_user_from_boards", held)
    transfer = asyncio.create_task(user_dao.update(db_obj=moving, obj_in={"tenant_id": s.other}))
    async with asyncio.timeout(10):
        await reached.wait()

    # When the org admin adds plain, whom the committed rows still place in Acme, and the add queues behind the transfer.
    adding = asyncio.create_task(s.call("oa", "POST", f"/boards/{s.roadmap}/members", {"user_id": str(plain)}))
    await wait_for_waiter(s, holders[0])
    release.set()
    _, refused = await asyncio.gather(transfer, adding)

    # Then the add learns that plain has left and refuses them, and no board row names them.
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"], detail["user_id"]) == (422, "invalid_board_user", str(plain))
    assert plain not in await s.roles()
    assert await s.db.fetchval("SELECT tenant_id FROM users WHERE id = %(user)s", {"user": plain}) == s.other
