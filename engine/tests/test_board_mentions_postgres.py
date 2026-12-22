"""Board mentions on real PostgreSQL: the ledger and its notifications, the checks behind their locks, and the picker.

The offline suite holds the rules to fakes. Here the same rules meet the real tables, statements and row locks: the
ledger is written through ``ON CONFLICT`` on a generated column, a company change races a save, and the candidate
lists are held to ``board_access`` and ``AgentDAO.list_visible_for_user``, which they must never drift from.
"""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from unittest.mock import ANY
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient, Response
from psycopg.conninfo import make_conninfo

from app.api import board_mentions as mention_routes
from app.core import access_cache, row_memo
from app.core.acl_locks import lock_agent, lock_tenants, lock_user
from app.core.domain.boards import BoardMentionKind, BoardRole
from app.core.domain.users import UserRole
from app.core.json_types import int_from_row, str_from_row, uuid_from_row
from app.core.notification_kinds import NotificationKind
from app.core.security import get_current_user
from app.dao.agent_dao import agent_dao
from app.dao.board_dao import board_dao, board_member_dao, board_mention_dao
from app.dao.board_mention_page import MentionCandidateWindow, MentionSource, MentionTargets
from app.dao.identity_dao import identity_dao
from app.dao.user_dao import user_dao
from app.db.connection import DbConnection, Row
from app.db.pool import close_pool, init_pool
from app.db.session import bind_crud_connection, connection_ctx
from app.records.board import BoardRecord
from app.records.user import UserRecord
from app.schemas.board_mentions import MentionRefIn
from app.services.board_access import board_access
from app.services.board_mentions import MentionOutcome, apply_mentions
from board_mentions_fixtures import REFUSED
from board_page_fixtures import (
    BoardStore,
    add_agent,
    add_board,
    add_column,
    add_comment,
    add_member,
    add_ticket,
    board_store,
)
from test_bootstrap_postgres import schema_db

__all__ = ["board_store", "schema_db"]

USER = BoardMentionKind.USER
AGENT = BoardMentionKind.AGENT


@dataclass
class Roadmap:
    """Acme's board Roadmap, with a ticket and a comment on it, people and agents of every kind around it, and the
    real pool, locks and tables behind the candidates route."""

    store: BoardStore
    board: BoardRecord
    ticket: UUID
    comment: UUID
    client: AsyncClient
    asking: list[UserRecord]
    people: dict[str, UserRecord] = field(default_factory=dict[str, UserRecord])
    agents: dict[str, UUID] = field(default_factory=dict[str, UUID])
    pids: list[int] = field(default_factory=list[int])

    @property
    def db(self) -> DbConnection:
        return self.store.db

    @property
    def acme(self) -> UUID:
        return self.store.tenant

    async def person(
        self,
        key: str,
        role: UserRole = UserRole.MEMBER,
        *,
        board_role: BoardRole | None = None,
        tenant: UUID | None = None,
        display_name: str | None = None,
        active: bool = True,
        platform: bool = False,
        identity: bool = True,
    ) -> UserRecord:
        """A person with an email (unless ``identity`` is off) and, given ``board_role``, a row on Roadmap."""
        company = tenant or self.acme
        who = None
        if identity:
            who = await identity_dao.create(
                obj_in={
                    "email": f"{key}@{company.hex[:6]}.test",
                    "email_verified": True,
                    "password_hash": "x",
                    "is_platform_admin": platform,
                }
            )
        user = await user_dao.create(
            obj_in={
                "identity_id": None if who is None else who.id,
                "tenant_id": company,
                "display_name": display_name or key,
                "role": role,
                "is_active": active,
                "quota_max_agents": 2,
            }
        )
        user.identity = who
        self.people[key] = user
        if board_role is not None:
            await add_member(self.db, self.board.id, user.id, board_role.value)
        return user

    async def agent(
        self,
        key: str,
        name: str,
        creator: UserRecord,
        *,
        mode: str = "company",
        system: bool = False,
        tenant: UUID | None = None,
        grant: UserRecord | None = None,
    ) -> UUID:
        agent_id = await add_agent(self.db, tenant or self.acme, creator.id)
        await self.db.execute(
            "UPDATE agents SET name = %s, access_mode = %s, is_system = %s WHERE id = %s",
            (name, mode, system, agent_id),
        )
        if grant is not None:
            await self.db.execute(
                "INSERT INTO agent_permissions (id, agent_id, scope_type, scope_id, access_level) "
                "VALUES (%s, %s, 'user', %s, 'use')",
                (uuid4(), agent_id, grant.id),
            )
        self.agents[key] = agent_id
        return agent_id

    def ref(self, who: str) -> MentionRefIn:
        return MentionRefIn(kind=USER, id=self.people[who].id)

    def agent_ref(self, key: str) -> MentionRefIn:
        return MentionRefIn(kind=AGENT, id=self.agents[key])

    def refused(self, case: str) -> MentionRefIn:
        """A ref the board admin ``ba`` may not mention, of one of the kinds in ``REFUSED``."""
        match case:
            case "other_organization_user":
                return self.ref("foreign")
            case "inactive_user":
                return self.ref("gone")
            case "platform_admin_by_role":
                return self.ref("psa_role")
            case "platform_admin_by_identity":
                return self.ref("psa_identity")
            case "user_outside_the_access_set":
                return self.ref("plain")
            case "unknown_user":
                return MentionRefIn(kind=USER, id=uuid4())
            case "agent_the_author_cannot_see":
                return self.agent_ref("vault")
            case "system_agent":
                return self.agent_ref("system")
            case "other_organization_agent":
                return self.agent_ref("elsewhere")
            case "unknown_agent":
                return MentionRefIn(kind=AGENT, id=uuid4())
            case _:
                raise ValueError(case)

    async def save(
        self,
        who: str,
        refs: Sequence[MentionRefIn],
        *,
        ticket: UUID | None = None,
        comment: UUID | None = None,
        title: str = "Ship it",
    ) -> MentionOutcome:
        """One save in its own transaction, as a ticket or comment write will make it."""
        async with connection_ctx() as db:
            self.pids.append(db.raw.info.backend_pid)
            return await apply_mentions(
                db,
                board=self.board,
                ticket_id=ticket or self.ticket,
                comment_id=comment,
                author=self.people[who],
                title=title,
                refs=refs,
            )

    async def ledger(self, source: UUID) -> set[tuple[str, UUID]]:
        rows = await self.db.fetchall(
            "SELECT target_kind, target_id FROM board_mentions WHERE source_id = %(source)s", {"source": source}
        )
        return {(str_from_row(row["target_kind"]), uuid_from_row(row["target_id"])) for row in rows}

    async def told(self, user: UUID | None = None) -> list[Row]:
        """The notifications of one person, oldest first; of everyone when ``user`` is None."""
        return await self.db.fetchall(
            "SELECT user_id, agent_id, type, title, body, link, ref_id, sender_name FROM notifications "
            "WHERE %(user)s::uuid IS NULL OR user_id = %(user)s ORDER BY created_at, id",
            {"user": user},
        )

    async def naming(self, user: UUID) -> int:
        """The rows of Acme's ledger that name the person as a target."""
        return int_from_row(
            await self.db.fetchval(
                "SELECT count(*) FROM board_mentions WHERE tenant_id = %(tenant)s "
                "AND target_kind = 'user' AND target_id = %(user)s",
                {"tenant": self.acme, "user": user},
            )
        )

    async def move(self, who: str) -> None:
        """Change the person's company to the other one, the way an admission or a transfer does."""
        user = await user_dao.get_with_identity(self.people[who].id, fresh=True)
        assert user is not None
        async with connection_ctx():
            _ = await user_dao.update(db_obj=user, obj_in={"tenant_id": self.store.other})

    async def blocked_behind_save(self, until: asyncio.Task[object]) -> bool:
        """Whether, before ``until`` finishes, something waits behind the transaction of the latest save."""
        while not until.done():
            blocked = int_from_row(
                await self.db.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE %(pid)s = ANY(pg_blocking_pids(pid))",
                    {"pid": self.pids[-1]},
                )
            )
            if blocked:
                return True
            await asyncio.sleep(0)
        return False

    async def save_is_waiting(self, saving: asyncio.Task[object]) -> bool:
        """Whether the latest save is held up by another transaction before it finishes."""
        while not saving.done():
            if self.pids and int_from_row(
                await self.db.fetchval("SELECT cardinality(pg_blocking_pids(%(pid)s))", {"pid": self.pids[-1]})
            ):
                return True
            await asyncio.sleep(0)
        return False

    async def candidates(self, who: str, board: UUID | None = None, /, **params: str | int) -> Response:
        self.asking[:] = [self.people[who]]
        return await self.client.get(f"/api/boards/{board or self.board.id}/mention-candidates", params=params)

    async def listed(self, who: str, **params: str | int) -> list[tuple[str, str]]:
        """The (kind, label) pairs of the first fifty candidates."""
        response = await self.candidates(who, limit=50, **params)
        assert response.status_code == 200, response.text
        return [(item["kind"], item["label"]) for item in response.json()["items"]]

    async def walk(
        self, who: str, size: int, *, after_first_page: Callable[[], Awaitable[None]] | None = None
    ) -> list[str]:
        """Every candidate id, page by page; ``after_first_page`` runs once the first page was read."""
        walked: list[str] = []
        params: dict[str, str | int] = {"limit": size}
        for _ in range(200):
            page = (await self.candidates(who, **params)).json()
            assert len(page["items"]) <= size
            walked += [item["id"] for item in page["items"]]
            if page["next_cursor"] is None:
                return walked
            params["cursor"] = page["next_cursor"]
            if after_first_page is not None and len(walked) == size:
                await after_first_page()
        raise AssertionError("the walk never reached the last page")

    def window(self, viewer: UserRecord, limit: int = 50) -> MentionCandidateWindow:
        return MentionCandidateWindow(self.board.id, self.acme, viewer.id, None, None, limit)


@pytest.fixture
async def roadmap(board_store: BoardStore, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Roadmap]:
    db = board_store.db
    schema = str_from_row(await db.fetchval("SELECT current_schema()"))
    monkeypatch.setenv("USER_SESSION_CACHE_TTL_SECONDS", "0")
    monkeypatch.setenv("TENANT_CACHE_TTL_SECONDS", "0")
    await init_pool(
        conninfo=make_conninfo(os.environ["BOOTSTRAP_TEST_DATABASE_URL"], options=f"-csearch_path={schema}"),
        min_size=1,
        max_size=8,
    )

    async def no_invalidation(bumps: Collection[UUID], drops: Collection[UUID]) -> None:
        return None

    monkeypatch.setattr(access_cache, "_invalidate_now", no_invalidation)
    row_memo.clear_row_memo()
    acme, other = board_store.tenant, board_store.other
    await db.execute("UPDATE tenants SET boards_enabled = TRUE WHERE id IN (%s, %s)", (acme, other))
    asking: list[UserRecord] = []
    app = FastAPI()
    app.include_router(mention_routes.router, prefix="/api", dependencies=[Depends(bind_crud_connection)])
    app.dependency_overrides[get_current_user] = lambda: asking[0]
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://mentions.test") as client:
            board_id = await add_board(db, acme, "Roadmap")
            record = await board_dao.get(board_id)
            assert record is not None
            column = await add_column(db, board_id, "To do", "a0")
            ticket = await add_ticket(db, column, "a0")
            world = Roadmap(board_store, record, ticket, await add_comment(db, ticket), client, asking)
            oa = await world.person("oa", UserRole.ORG_ADMIN)
            ba = await world.person("ba", board_role=BoardRole.ADMIN)
            bm = await world.person("bm", board_role=BoardRole.MEMBER)
            _ = await world.person("plain")
            _ = await world.person("gone", board_role=BoardRole.MEMBER, active=False)
            _ = await world.person("psa_role", UserRole.PLATFORM_ADMIN, board_role=BoardRole.MEMBER)
            _ = await world.person("psa_identity", board_role=BoardRole.MEMBER, platform=True)
            _ = await world.person("foreign", board_role=BoardRole.MEMBER, tenant=other)
            _ = await world.person("nameless", board_role=BoardRole.MEMBER, identity=False)
            _ = await world.agent("shared", "Helper", bm)
            _ = await world.agent("notes", "Notes", ba, mode="private")
            _ = await world.agent("vault", "Vault", oa, mode="private")
            _ = await world.agent("secret", "Secret", oa, mode="custom", grant=bm)
            _ = await world.agent("system", "Core", oa, system=True)
            _ = await world.agent("elsewhere", "Elsewhere", world.people["foreign"], tenant=other)
            yield world
    finally:
        await close_pool()


@pytest.mark.parametrize("case", REFUSED)
async def test_a_ref_the_author_may_not_mention_is_a_422_that_stores_and_tells_nothing(roadmap: Roadmap, case: str):
    # Given a saved mention of a member.
    _ = await roadmap.save("ba", [roadmap.ref("bm")], title="First")
    before = (await roadmap.ledger(roadmap.ticket), len(await roadmap.told()))

    # When an edit keeps it, adds the organization admin and adds a ref the author may not mention.
    with pytest.raises(HTTPException) as refused:
        _ = await roadmap.save("ba", [roadmap.ref("bm"), roadmap.ref("oa"), roadmap.refused(case)])

    # Then it is the typed 422 and the whole save rolled back: no row was added or removed and nobody was told.
    assert refused.value.status_code == 422
    assert refused.value.detail == {"code": "invalid_mention", "message": ANY}
    assert (await roadmap.ledger(roadmap.ticket), len(await roadmap.told())) == before


async def test_a_save_writes_one_row_per_distinct_ref_and_tells_each_new_person_once(roadmap: Roadmap):
    # Given a board admin who mentions a member, an agent, the member again and themselves in a ticket's description.
    ba, bm, helper = roadmap.people["ba"], roadmap.people["bm"], roadmap.agents["shared"]
    refs = [roadmap.ref("bm"), roadmap.agent_ref("shared"), roadmap.ref("bm"), roadmap.ref("ba")]

    # When they save it twice, and mention the member in a comment on the same ticket.
    first = await roadmap.save("ba", refs)
    again = await roadmap.save("ba", refs)
    _ = await roadmap.save("ba", [roadmap.ref("bm")], comment=roadmap.comment)

    # Then each source holds one row per distinct target, and the agent was reported new only the first time.
    assert await roadmap.ledger(roadmap.ticket) == {(USER.value, bm.id), (USER.value, ba.id), (AGENT.value, helper)}
    assert await roadmap.ledger(roadmap.comment) == {(USER.value, bm.id)}
    assert (first.new_agent_ids, again.new_agent_ids) == ((helper,), ())

    # And the rows carry their ticket, comment, generated source and author.
    rows = await roadmap.db.fetchall(
        "SELECT comment_id, source_id, ticket_id, created_by FROM board_mentions "
        "WHERE target_kind = 'user' AND target_id = %(user)s ORDER BY comment_id NULLS FIRST",
        {"user": bm.id},
    )
    assert [(row["comment_id"], row["source_id"], row["ticket_id"]) for row in rows] == [
        (None, roadmap.ticket, roadmap.ticket),
        (roadmap.comment, roadmap.comment, roadmap.ticket),
    ]
    assert {row["created_by"] for row in rows} == {ba.id}

    # And the member was told once per source, in the shape a client opens; nobody else was told, an agent least of all.
    link = f"/app/boards/{roadmap.board.id}?ticket={roadmap.ticket}"
    notice = (NotificationKind.MENTION.value, "ba mentioned you in a ticket", 'You were mentioned in "Ship it"', link)
    told = await roadmap.told()
    assert [(row["type"], row["title"], row["body"], row["link"]) for row in told] == [notice, notice]
    assert {(row["user_id"], row["agent_id"], row["ref_id"], row["sender_name"]) for row in told} == {
        (bm.id, None, roadmap.ticket, "ba")
    }


async def test_removing_a_ref_deletes_only_its_row_in_only_its_own_source(roadmap: Roadmap):
    # Given a description and a comment that both mention a member and an agent.
    bm, helper = roadmap.people["bm"], roadmap.agents["shared"]
    refs = [roadmap.ref("bm"), roadmap.agent_ref("shared")]
    _ = await roadmap.save("ba", refs)
    _ = await roadmap.save("ba", refs, comment=roadmap.comment)

    # When the description drops the agent and the comment drops everything.
    _ = await roadmap.save("ba", [roadmap.ref("bm")])
    _ = await roadmap.save("ba", [], comment=roadmap.comment)

    # Then the description keeps the member alone and the comment keeps nothing.
    assert (await roadmap.ledger(roadmap.ticket), await roadmap.ledger(roadmap.comment)) == (
        {(USER.value, bm.id)},
        set(),
    )

    # And putting the agent back reports it as new again.
    readded = await roadmap.save("ba", refs)
    assert readded.new_agent_ids == (helper,)


async def test_two_saves_of_the_same_new_refs_at_once_report_them_new_once(roadmap: Roadmap):
    # Given two board people who save the same mentions of one description at the same moment.
    refs = [roadmap.ref("bm"), roadmap.agent_ref("shared")]

    # When both saves run.
    outcomes = await asyncio.gather(roadmap.save("ba", refs), roadmap.save("oa", refs))

    # Then one of them added the agent and the member was told once, whichever went first.
    assert sorted(len(outcome.new_agent_ids) for outcome in outcomes) == [0, 1]
    assert len(await roadmap.told(roadmap.people["bm"].id)) == 1
    assert len(await roadmap.ledger(roadmap.ticket)) == 2


@pytest.mark.parametrize("held", ["organization", "person", "agent"])
async def test_a_save_waits_for_whoever_holds_a_row_it_has_to_lock(roadmap: Roadmap, held: str):
    # Given a saved text that mentions a member and an agent, and another transaction that holds, exclusively, the
    # organization, that member or that agent.
    bm, helper = roadmap.people["bm"], roadmap.agents["shared"]
    refs = [roadmap.ref("bm"), roadmap.agent_ref("shared")]
    _ = await roadmap.save("ba", refs)
    take: dict[str, Callable[[DbConnection], Awaitable[None]]] = {
        "organization": lambda db: lock_tenants(db, (roadmap.acme,)),
        "person": lambda db: lock_user(db, bm.id, roadmap.acme),
        "agent": lambda db: lock_agent(db, helper, roadmap.acme),
    }
    holding, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with connection_ctx() as db:
            await take[held](db)
            holding.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    async with asyncio.timeout(30):
        await holding.wait()

    # When the same text is saved again. It adds no row and tells nobody, so no insert and no foreign key check can be
    # what holds it up: only a lock it takes itself can.
    roadmap.pids.clear()
    saving = asyncio.create_task(roadmap.save("ba", refs))
    async with asyncio.timeout(30):
        waited = await roadmap.save_is_waiting(saving)

    # Then it waited for the holder, and once the holder is done it finished with nothing added or told twice.
    release.set()
    async with asyncio.timeout(30):
        _ = await asyncio.gather(holder, saving)
    assert waited
    assert await roadmap.ledger(roadmap.ticket) == {(USER.value, bm.id), (AGENT.value, helper)}
    assert len(await roadmap.told()) == 1


async def test_a_company_change_that_arrives_between_the_checks_and_the_write_leaves_no_mention_of_the_moved_person(
    roadmap: Roadmap, monkeypatch: pytest.MonkeyPatch
):
    # Given a save that mentions a board member, held back after its checks and before its write.
    bm = roadmap.people["bm"]
    reached, proceed = asyncio.Event(), asyncio.Event()
    write = board_mention_dao.replace_for_source

    async def held_back(source: MentionSource, wanted: MentionTargets) -> MentionTargets:
        reached.set()
        await proceed.wait()
        return await write(source, wanted)

    monkeypatch.setattr(board_mention_dao, "replace_for_source", held_back)
    saving = asyncio.create_task(roadmap.save("ba", [roadmap.ref("bm")]))
    async with asyncio.timeout(30):
        await reached.wait()

    # When that member is moved to the other organization at that moment.
    moving = asyncio.create_task(roadmap.move("bm"))
    async with asyncio.timeout(30):
        held_up = await roadmap.blocked_behind_save(moving)
    proceed.set()
    async with asyncio.timeout(30):
        _ = await asyncio.gather(saving, moving)

    # Then the move waited for the save, and no row of the old company names the moved member.
    assert held_up
    assert await roadmap.db.fetchval("SELECT tenant_id FROM users WHERE id = %s", (bm.id,)) == roadmap.store.other
    assert await roadmap.naming(bm.id) == 0


async def test_a_member_who_has_already_moved_to_another_company_is_a_422_and_stores_nothing(roadmap: Roadmap):
    # Given a board member who moved to the other organization.
    await roadmap.move("bm")

    # When a save mentions them.
    with pytest.raises(HTTPException) as refused:
        _ = await roadmap.save("ba", [roadmap.ref("bm")])

    # Then it is the typed 422 and nothing was stored.
    assert (refused.value.status_code, refused.value.detail) == (422, {"code": "invalid_mention", "message": ANY})
    assert (await roadmap.ledger(roadmap.ticket), await roadmap.naming(roadmap.people["bm"].id)) == (set(), 0)


async def test_the_picker_lists_the_board_access_set_by_email_then_the_agents_the_caller_sees(roadmap: Roadmap):
    # Given people of every kind around Roadmap: members, an inactive one, platform admins by role and by identity,
    # one with no row on the board, one of another organization with a row, and one with no identity at all.
    people = roadmap.people

    # When a board admin lists the candidates.
    response = await roadmap.candidates("ba")

    # Then they are the organization admin and the board's people by email, a person with no email by name, then the
    # agents the board admin sees: the shared one and their own private one. No one else is in the list.
    users = sorted(
        (people[who].email or people[who].display_name, people[who].id, people[who].avatar_url)
        for who in ("oa", "ba", "bm", "nameless")
    )
    agents = [(roadmap.agents["shared"], "Helper"), (roadmap.agents["notes"], "Notes")]
    assert response.status_code == 200
    assert response.json() == {
        "items": [
            *({"kind": "user", "id": str(uid), "label": label, "avatar_url": url} for label, uid, url in users),
            *({"kind": "agent", "id": str(aid), "label": label, "avatar_url": None} for aid, label in agents),
        ],
        "next_cursor": None,
    }


async def test_the_people_a_text_may_mention_are_exactly_the_people_board_access_admits(roadmap: Roadmap):
    # Given every person around the board, and who ``board_access`` lets onto it.
    admitted: set[UUID] = set()
    for person in roadmap.people.values():
        user = await user_dao.get_with_identity(person.id, fresh=True)
        assert user is not None
        member = await board_member_dao.get(roadmap.board.id, user.id)
        if board_access(user, roadmap.board, member) is not None:
            admitted.add(user.id)

    # When the statements answer for the same people, as a check and as a list.
    everyone = [person.id for person in roadmap.people.values()]
    checked = await board_mention_dao.mentionable_users(roadmap.board.id, roadmap.acme, everyone)
    listed = {c.id for c in await board_mention_dao.list_user_candidates(roadmap.window(roadmap.people["oa"]))}

    # Then they all give that set, which is not trivially all or none of them.
    assert checked == listed == admitted
    assert admitted == {roadmap.people[who].id for who in ("oa", "ba", "bm", "nameless")}


async def test_the_agents_a_text_may_mention_are_exactly_the_agents_the_caller_sees_but_the_system_ones(
    roadmap: Roadmap,
):
    # Given four callers who see different agents.
    everything = list(roadmap.agents.values())
    views: dict[str, set[UUID]] = {}
    for who in ("oa", "ba", "bm", "plain"):
        viewer = roadmap.people[who]

        # When the statements answer for each, beside the rule every agent list is built on.
        visible = await agent_dao.list_visible_for_user(user_id=viewer.id, tenant_id=roadmap.acme, role=viewer.role)
        seen = {agent.id for agent in visible} - {roadmap.agents["system"]}
        checked = await board_mention_dao.mentionable_agents(roadmap.acme, viewer.id, everything)
        listed = {c.id for c in await board_mention_dao.list_agent_candidates(roadmap.window(viewer))}

        # Then they agree.
        assert checked == listed == seen
        views[who] = seen

    # And the callers' views really differ, so the agreement is not vacuous.
    assert len({frozenset(view) for view in views.values()}) == 4


async def test_a_search_matches_literally_on_email_name_and_agent_name_ignoring_case(roadmap: Roadmap):
    # Given people and agents whose names hold the characters LIKE treats as wildcards.
    _ = await roadmap.person("pct", board_role=BoardRole.MEMBER, display_name="50% off")
    _ = await roadmap.person("und", board_role=BoardRole.MEMBER, display_name="a_b")
    _ = await roadmap.person("any", board_role=BoardRole.MEMBER, display_name="axb")
    _ = await roadmap.person("bsl", board_role=BoardRole.MEMBER, display_name="c\\d")
    _ = await roadmap.person("zed", board_role=BoardRole.MEMBER, display_name="Zed Quark")
    oa = roadmap.people["oa"]
    for key, name in (("pa", "100%"), ("ua", "snake_case"), ("xa", "snakeXcase"), ("ba2", "back\\slash")):
        _ = await roadmap.agent(key, name, oa)

    # When the candidates are searched for each character, and by a fragment of a display name or an email.
    percent = await roadmap.listed("oa", q="%")
    underscore = await roadmap.listed("oa", q="_")
    backslash = await roadmap.listed("oa", q="\\")
    snake = await roadmap.listed("oa", q="SNAKE_")
    display = await roadmap.listed("oa", q="quark")
    email = await roadmap.listed("oa", q="zed@")

    # Then each character matches only itself, case is ignored, and the label of a person stays their email.
    zed = roadmap.people["zed"].email or ""
    assert percent == [("user", roadmap.people["pct"].email), ("agent", "100%")]
    assert underscore == [("user", roadmap.people["und"].email), ("agent", "snake_case")]
    assert backslash == [("user", roadmap.people["bsl"].email), ("agent", "back\\slash")]
    assert snake == [("agent", "snake_case")]
    assert (display, email) == ([("user", zed)], [("user", zed)])


@pytest.mark.parametrize("size", [1, 2, 4])
async def test_paging_people_then_agents_never_repeats_or_skips_and_equal_names_keep_a_stable_order(
    roadmap: Roadmap, size: int
):
    # Given agents whose names are equal ignoring case, beside the people and the other agents.
    oa = roadmap.people["oa"]
    for key, name in (("ada1", "Ada"), ("ada2", "ada"), ("ada3", "ADA")):
        _ = await roadmap.agent(key, name, oa)
    everything = [item["id"] for item in (await roadmap.candidates("oa", limit=50)).json()["items"]]

    # When the list is walked page by page.
    walked = await roadmap.walk("oa", size)

    # Then the pages add up to the whole list: people first, nothing repeated and nothing skipped.
    assert walked == everything
    assert len(set(walked)) == len(walked) >= 8


async def test_a_walk_keeps_its_place_when_a_candidate_is_added_before_and_after_the_cursor(roadmap: Roadmap):
    # Given the list as it stands, and a walk that has read its first page of two.
    everything = [item["id"] for item in (await roadmap.candidates("oa", limit=50)).json()["items"]]
    added: list[str] = []

    async def add_around_the_cursor() -> None:
        if added:
            return
        early = await roadmap.person("aaa", board_role=BoardRole.MEMBER)
        late = await roadmap.agent("zulu", "Zulu", roadmap.people["oa"])
        added.extend((str(early.id), str(late)))

    # When a person who sorts before everything and an agent who sorts after everything arrive between the pages.
    walked = await roadmap.walk("oa", 2, after_first_page=add_around_the_cursor)

    # Then the walk repeats nothing and skips nothing it had, and shows the late agent but not the early person.
    assert walked == [*everything, added[1]]
