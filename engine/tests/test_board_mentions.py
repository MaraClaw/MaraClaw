"""Board mentions with fakes: what a text may mention, who is told, what the ledger keeps and the candidates route."""

from unittest.mock import ANY
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.domain.boards import MAX_MENTIONS_PER_TEXT, BoardMentionKind
from app.core.domain.users import UserRole
from app.core.notification_kinds import NotificationKind
from board_mentions_fixtures import REFUSED, Mentions, mentions, world

__all__ = ["mentions", "world"]

USER = BoardMentionKind.USER
AGENT = BoardMentionKind.AGENT


async def test_a_board_member_who_is_mentioned_is_stored_and_notified_once(mentions: Mentions):
    # Given an author whose display name is far longer than a notification title allows.
    author = mentions.world.people["ba"]
    author.display_name = "Ana " * 80
    ticket = uuid4()

    # When they mention a board member in the ticket's description.
    outcome = await mentions.apply("ba", [mentions.ref("bm")], ticket=ticket, title="Ship it")

    # Then the ledger holds the ref, the member is told once about that ticket, and no agent is reported.
    member = mentions.world.people["bm"]
    assert outcome.new_agent_ids == ()
    assert mentions.rows(ticket) == {(USER, member.id)}
    [sent] = mentions.sent
    assert (sent.user_id, sent.agent_id, sent.kind) == (member.id, None, NotificationKind.MENTION)
    assert sent.link == f"/app/boards/{mentions.board.id}?ticket={ticket}"
    assert sent.ref_id == ticket
    assert len(sent.title) <= 200
    assert "Ship it" in sent.body
    assert sent.sender_name is not None
    assert len(sent.sender_name) <= 100


async def test_resaving_the_same_text_notifies_nobody_twice(mentions: Mentions):
    # Given a text that mentions a member and an agent, saved once.
    ticket, agent = uuid4(), mentions.add_agent()
    refs = [mentions.ref("bm"), agent]
    _ = await mentions.apply("ba", refs, ticket=ticket)

    # When the same text is saved again.
    again = await mentions.apply("ba", refs, ticket=ticket)

    # Then nothing is new: no second notification, and the agent is not reported again.
    assert len(mentions.sent) == 1
    assert again.new_agent_ids == ()
    assert len(mentions.rows(ticket)) == 2


async def test_adding_one_new_ref_notifies_exactly_that_target(mentions: Mentions):
    # Given a text that mentions the board member.
    ticket = uuid4()
    _ = await mentions.apply("ba", [mentions.ref("bm")], ticket=ticket)

    # When an edit keeps that ref and adds the organization admin.
    _ = await mentions.apply("ba", [mentions.ref("bm"), mentions.ref("oa")], ticket=ticket)

    # Then only the added person was told, once more.
    told = [sent.user_id for sent in mentions.sent]
    assert told == [mentions.world.people["bm"].id, mentions.world.people["oa"].id]


async def test_the_author_may_mention_themselves_and_is_never_told(mentions: Mentions):
    # Given an author who mentions themselves and a member.
    ticket = uuid4()

    # When the text is saved.
    _ = await mentions.apply("ba", [mentions.ref("ba"), mentions.ref("bm")], ticket=ticket)

    # Then both refs are stored, and only the member is told.
    assert {uid for _, uid in mentions.rows(ticket)} == {mentions.world.people[who].id for who in ("ba", "bm")}
    assert [sent.user_id for sent in mentions.sent] == [mentions.world.people["bm"].id]


async def test_an_agent_is_reported_as_new_and_never_sent_a_notification(mentions: Mentions):
    # Given a text that mentions an agent the author sees.
    ticket, agent = uuid4(), mentions.add_agent("Scribe")

    # When it is saved, and saved again.
    first = await mentions.apply("ba", [agent], ticket=ticket)
    second = await mentions.apply("ba", [agent], ticket=ticket)

    # Then the agent is reported once, stored, and no notification went to anyone.
    assert (first.new_agent_ids, second.new_agent_ids) == ((agent.id,), ())
    assert mentions.rows(ticket) == {(AGENT, agent.id)}
    assert mentions.sent == []


async def test_removing_a_ref_deletes_its_row_and_adding_it_back_counts_as_new(mentions: Mentions):
    # Given a text that mentions an agent and a member.
    ticket, agent = uuid4(), mentions.add_agent()
    member = mentions.ref("bm")
    _ = await mentions.apply("ba", [agent, member], ticket=ticket)

    # When an edit removes the agent, then another edit puts both back.
    _ = await mentions.apply("ba", [member], ticket=ticket)
    removed = mentions.rows(ticket)
    readded = await mentions.apply("ba", [agent, member], ticket=ticket)

    # Then the agent's row was gone in between and is new again, and the member who stayed was not told again.
    assert removed == {(USER, member.id)}
    assert readded.new_agent_ids == (agent.id,)
    assert len(mentions.sent) == 1


async def test_a_member_removed_and_mentioned_again_is_told_again(mentions: Mentions):
    # Given a text that mentions a member, then an edit that drops every mention.
    ticket, member = uuid4(), mentions.ref("bm")
    _ = await mentions.apply("ba", [member], ticket=ticket)
    _ = await mentions.apply("ba", [], ticket=ticket)

    # When a later edit mentions the member again.
    _ = await mentions.apply("ba", [member], ticket=ticket)

    # Then the dropped row was deleted, so the member is told a second time.
    assert [sent.user_id for sent in mentions.sent] == [member.id, member.id]


async def test_a_comments_refs_and_the_descriptions_refs_are_separate_sources(mentions: Mentions):
    # Given a ticket whose description and one comment both mention the member.
    ticket, comment, member = uuid4(), uuid4(), mentions.ref("bm")
    _ = await mentions.apply("ba", [member], ticket=ticket)
    _ = await mentions.apply("ba", [member], ticket=ticket, comment=comment)

    # When the comment is edited to drop its mention.
    _ = await mentions.apply("ba", [], ticket=ticket, comment=comment)

    # Then the description keeps its row, the comment has none, and each first mention told the member.
    assert (mentions.rows(ticket), mentions.rows(comment)) == ({(USER, member.id)}, set())
    assert len(mentions.sent) == 2


@pytest.mark.parametrize("case", REFUSED)
async def test_a_ref_the_author_may_not_mention_is_a_422_and_stores_nothing(mentions: Mentions, case: str):
    # Given a text that mentions a member, and an edit that drops the member for a ref the author may not mention.
    ticket = uuid4()
    _ = await mentions.apply("ba", [mentions.ref("bm")], ticket=ticket)
    before = (mentions.rows(ticket), len(mentions.sent))

    # When the edit is saved.
    with pytest.raises(HTTPException) as refused:
        _ = await mentions.apply("ba", [mentions.refused(case)], ticket=ticket)

    # Then it is the typed 422, and the earlier mention was neither deleted nor was anyone told.
    assert refused.value.status_code == 422
    assert refused.value.detail == {"code": "invalid_mention", "message": ANY}
    assert (mentions.rows(ticket), len(mentions.sent)) == before


async def test_twenty_one_refs_are_a_typed_422_before_any_lock_and_twenty_are_accepted(mentions: Mentions):
    # Given more members than a text may mention.
    members = [mentions.user_ref(mentions.add_person()) for _ in range(MAX_MENTIONS_PER_TEXT + 1)]
    ticket = uuid4()

    # When one text names all of them.
    with pytest.raises(HTTPException) as refused:
        _ = await mentions.apply("ba", members, ticket=ticket)

    # Then it is refused with the typed code before anything was locked, read or written.
    assert refused.value.status_code == 422
    assert refused.value.detail == {"code": "too_many_mentions", "message": ANY, "limit": MAX_MENTIONS_PER_TEXT}
    assert (mentions.events, mentions.rows(ticket)) == ([], set())

    # And the first twenty alone are fine, even with one of them repeated: the limit counts distinct refs.
    _ = await mentions.apply("ba", [*members[:MAX_MENTIONS_PER_TEXT], members[0]], ticket=ticket)
    assert len(mentions.rows(ticket)) == MAX_MENTIONS_PER_TEXT


async def test_a_duplicate_ref_in_one_payload_collapses_to_one_row_and_one_notification(mentions: Mentions):
    # Given a payload that names the same member and the same agent three times each.
    ticket, agent, member = uuid4(), mentions.add_agent(), mentions.ref("bm")

    # When it is saved.
    outcome = await mentions.apply("ba", [member, agent, member, agent, member, agent], ticket=ticket)

    # Then there is one row per target, one notification and one reported agent.
    assert mentions.rows(ticket) == {(USER, member.id), (AGENT, agent.id)}
    assert len(mentions.sent) == 1
    assert outcome.new_agent_ids == (agent.id,)


async def test_the_locks_come_before_any_read_or_write_and_users_are_locked_in_ascending_order(mentions: Mentions):
    # Given a text that mentions two people and an agent.
    agent = mentions.add_agent()
    refs = [mentions.ref("oa"), mentions.ref("bm"), agent]
    ids = sorted(mentions.world.people[who].id for who in ("oa", "bm"))

    # When it is saved.
    _ = await mentions.apply("ba", refs, ticket=uuid4())

    # Then the organization is locked shared, then each person shared in ascending id order, then the agent, and only
    # then are the people and agents read and the ledger written.
    expected = ["lock:tenant:shared", *(f"lock:user:{uid}:shared" for uid in ids), f"lock:agent:{agent.id}"]
    assert mentions.events[: len(expected)] == expected
    assert [event for event in mentions.events[len(expected) :] if event.startswith("lock:")] == []
    assert mentions.events.index("write") > mentions.events.index("read:users")
    assert mentions.events.index("write") > mentions.events.index("read:agents")


async def test_a_text_with_no_refs_takes_no_lock_and_still_clears_the_old_rows(mentions: Mentions):
    # Given a text that mentions a member.
    ticket = uuid4()
    _ = await mentions.apply("ba", [mentions.ref("bm")], ticket=ticket)
    mentions.events.clear()

    # When an edit leaves no mention at all.
    _ = await mentions.apply("ba", [], ticket=ticket)

    # Then the row is deleted with no lock and no read of people or agents.
    assert mentions.events == ["write"]
    assert mentions.rows(ticket) == set()


async def test_candidates_are_the_access_set_and_the_agents_the_caller_sees(mentions: Mentions):
    # Given people and agents of every kind around Roadmap.
    people = mentions.world.people
    seen = mentions.add_agent("Helper")
    _ = mentions.add_agent("Private", viewers=frozenset({people["oa"].id}))
    _ = mentions.add_agent("Core", is_system=True)
    _ = mentions.add_agent("Elsewhere", tenant=mentions.world.other_id)
    _ = mentions.add_person(active=False)
    _ = mentions.add_person(UserRole.PLATFORM_ADMIN)
    _ = mentions.add_person(platform=True)

    # When a board admin lists the candidates.
    response = await mentions.candidates("ba")

    # Then they are the organization admin, themselves and the member by email, then the agent they see.
    users = sorted((people[who].email or "", people[who].id) for who in ("oa", "ba", "bm"))
    assert response.status_code == 200
    assert response.json() == {
        "items": [
            *({"kind": "user", "id": str(uid), "label": email, "avatar_url": None} for email, uid in users),
            {"kind": "agent", "id": str(seen.id), "label": "Helper", "avatar_url": None},
        ],
        "next_cursor": None,
    }


@pytest.mark.parametrize(
    ("who", "status"),
    [("pa", 403), ("pa_identity", 403), ("loner", 404), ("plain", 404), ("foreign_oa", 404)],
)
async def test_nobody_who_cannot_reach_the_board_gets_candidates_and_the_cursor_is_not_read_first(
    mentions: Mentions, who: str, status: int
):
    # Given a board the caller cannot reach (or a platform admin who has no board content).
    # When they ask with a cursor that would be refused if it were read.
    response = await mentions.candidates(who, cursor="not-a-cursor")

    # Then the access refusal comes first, never the cursor's 400.
    assert response.status_code == status


async def test_a_platform_admin_is_refused_with_the_typed_code_and_boards_off_is_typed_too(mentions: Mentions):
    # When a platform admin asks, and then the organization has boards turned off.
    platform = await mentions.candidates("pa")
    mentions.world.set_boards(False)
    off = await mentions.candidates("ba")

    # Then each refusal carries its own code.
    assert platform.json()["detail"]["code"] == "platform_admin_no_content"
    assert (off.status_code, off.json()["detail"]["code"]) == (403, "boards_disabled")


async def test_someone_who_reaches_the_board_gets_a_400_for_a_cursor_that_is_not_theirs(mentions: Mentions):
    # When a board member asks with a cursor nobody issued.
    response = await mentions.candidates("bm", cursor="not-a-cursor")

    # Then the cursor is refused.
    assert (response.status_code, response.json()["detail"]) == (400, "Invalid page cursor")


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 51}, {"kind": "robot"}, {"q": "x" * 101}, {"q": "a\x00b"}, {"cursor": "c" * 2049}],
    ids=["limit-0", "limit-51", "kind", "q-length", "q-nul", "cursor-length"],
)
async def test_the_candidate_query_refuses_what_it_cannot_search_for(mentions: Mentions, params: dict[str, str | int]):
    response = await mentions.candidates("ba", **params)

    assert response.status_code == 422


async def test_a_cursor_continues_only_its_own_board_kind_and_search(mentions: Mentions):
    # Given a first page of a user search, so a cursor of that view exists.
    first = await mentions.candidates("oa", kind="user", limit=1)
    cursor = first.json()["next_cursor"]
    assert cursor is not None

    # When it is used for another kind, another search or another board.
    other_kind = await mentions.candidates("oa", kind="agent", cursor=cursor)
    other_search = await mentions.candidates("oa", kind="user", q="example", cursor=cursor)
    other_board = await mentions.candidates("oa", mentions.world.ops, kind="user", cursor=cursor)
    same = await mentions.candidates("oa", kind="user", limit=1, cursor=cursor)

    # Then each is refused with the 400 and only the view that issued it continues.
    assert [r.status_code for r in (other_kind, other_search, other_board)] == [400, 400, 400]
    assert same.status_code == 200


@pytest.mark.parametrize("size", [1, 2, 3])
async def test_paging_users_then_agents_is_gap_free_and_never_repeats(mentions: Mentions, size: int):
    # Given three people and three agents, two of them with the same name.
    for name in ("Zed", "Ada", "Ada"):
        _ = mentions.add_agent(name)
    everything = (await mentions.candidates("ba", limit=50)).json()["items"]
    assert [item["kind"] for item in everything] == ["user"] * 3 + ["agent"] * 3

    # When the list is walked page by page.
    walked: list[dict[str, object]] = []
    params: dict[str, str | int] = {"limit": size}
    while True:
        page = (await mentions.candidates("ba", **params)).json()
        assert len(page["items"]) <= size
        walked += page["items"]
        if page["next_cursor"] is None:
            break
        params["cursor"] = page["next_cursor"]

    # Then the pages add up to the whole list: nothing repeated, nothing skipped, users before agents.
    assert walked == everything
