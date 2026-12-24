from datetime import UTC, date, datetime, timedelta

from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.okr_dao import okr_objective_dao
from app.dao.okr_outreach_context_dao import okr_outreach_context_dao as context
from app.records.okr_outreach_context import OkrPeriod, OutreachMember
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db, member
from okr_outreach_fixtures import (
    PERIOD_END,
    PERIOD_START,
    chat_message,
    chat_session,
    key_result,
    objective,
    okr_world,
    tracked_agent,
    tracked_member,
)

__all__ = ["broadcast_db"]

PERIOD = OkrPeriod(PERIOD_START, PERIOD_END)
NOON = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


async def test_members_are_the_active_tracked_people_among_those_asked(broadcast_db: PersistenceDB):
    # Given an active tracked person, an inactive tracked one and an active person nobody tracks.
    world = await okr_world(broadcast_db)
    bob = await tracked_member(broadcast_db, world, "Bob", open_id="ou_1", external_id="ext_1")
    gone = await tracked_member(broadcast_db, world, "Gone", status="inactive")
    stray = await tracked_member(broadcast_db, world, "Stray", tracked=False)

    # When all three are asked for.
    found = await context.members(world.agent_id, [bob, gone, stray])

    # Then only the active tracked person comes back, with the identities a channel needs.
    assert found == [OutreachMember(bob, "Bob", None, "ou_1", "ext_1")]


async def test_tracked_agents_can_be_asked_for_by_id(broadcast_db: PersistenceDB):
    # Given a running and a stopped tracked agent and a running one outside the ask.
    world = await okr_world(broadcast_db)
    running, stopped = (
        await tracked_agent(broadcast_db, world, "Run"),
        await tracked_agent(broadcast_db, world, "Stop", status="stopped"),
    )
    other = await tracked_agent(broadcast_db, world, "Other")

    # When the first two are asked for.
    found = await agent_agent_relationship_dao.list_target_agents(
        world.agent_id, exclude_statuses=["stopped", "error"], agent_ids=[running, stopped]
    )

    # Then only the running one is returned.
    assert [agent.id for agent in found] == [running]
    assert other not in {agent.id for agent in found}


async def test_coverage_can_be_asked_for_only_some_owners(broadcast_db: PersistenceDB):
    # Given objectives owned by three people.
    world = await okr_world(broadcast_db)
    ana, ben, cy = [(await member(broadcast_db, world.tenant_id)).id for _ in range(3)]
    for owner in (ana, ben):
        _ = await objective(broadcast_db, world, owner)

    # When coverage is asked for Ana and Cy.
    covered = await okr_objective_dao.list_owner_ids_for_period(
        world.tenant_id, period_start=PERIOD_START, period_end=PERIOD_END, owner_ids=[ana, cy]
    )

    # Then only Ana is covered.
    assert covered == {ana}


async def test_session_users_resolve_external_session_identities(broadcast_db: PersistenceDB):
    # Given a Feishu and a DingTalk person who chatted with the agent.
    world = await okr_world(broadcast_db)
    ana, ben = await member(broadcast_db, world.tenant_id), await member(broadcast_db, world.tenant_id)
    await chat_session(broadcast_db, world, ana.id, "feishu_p2p_ou_9")
    await chat_session(broadcast_db, world, ben.id, "dingtalk_p2p_ext_7")

    # When the identities of several members are resolved at once.
    patterns = ["feishu_p2p_ou_9", "feishu_p2p_ext_7", "dingtalk_p2p_ext_7", "feishu_p2p_nobody"]
    found = await context.session_users(world.agent_id, patterns)

    # Then each known session names its platform user.
    assert found == {"feishu_p2p_ou_9": ana.id, "dingtalk_p2p_ext_7": ben.id}


async def test_recent_messages_are_three_per_person_oldest_first_and_cut_to_120_characters(broadcast_db: PersistenceDB):
    # Given five messages from one person, one from another, a tool row and one for another agent's talk.
    world = await okr_world(broadcast_db)
    ana, ben, cy = [await member(broadcast_db, world.tenant_id) for _ in range(3)]
    for hour in range(5):
        await chat_message(broadcast_db, world, ana.id, f"m{hour}", NOON + timedelta(hours=hour))
    await chat_message(broadcast_db, world, ana.id, "x" * 300, NOON + timedelta(hours=5), role="user")
    await chat_message(broadcast_db, world, ana.id, '{"tool": "call"}', NOON + timedelta(hours=6), role="tool_call")
    await chat_message(broadcast_db, world, ben.id, "hello", NOON)

    # When the recent messages of all three are read.
    found = await context.recent_messages(world.agent_id, [ana.id, ben.id, cy.id])

    # Then Ana has her latest three conversational messages oldest first, the long one cut, Cy none.
    assert [message.content for message in found[ana.id]] == ["m3", "m4", "x" * 120]
    assert [(message.role, message.created_at) for message in found[ana.id]][-1] == ("user", NOON + timedelta(hours=5))
    assert [message.content for message in found[ben.id]] == ["hello"]
    assert cy.id not in found


async def test_recent_messages_leave_out_side_questions_and_their_answers(broadcast_db: PersistenceDB):
    # Given an ordinary message before a side question and its answer.
    world = await okr_world(broadcast_db)
    ana = await member(broadcast_db, world.tenant_id)
    for hour, (role, text) in enumerate([("user", "report sent"), ("user", "/btw why?"), ("assistant", "Because.")]):
        await chat_message(broadcast_db, world, ana.id, text, NOON + timedelta(hours=hour), role=role)
    await broadcast_db.admin.execute(
        "WITH chat AS (INSERT INTO chat_sessions (id, agent_id, user_id, title) "
        "VALUES (gen_random_uuid(), %(agent)s, %(user)s, 'Web') RETURNING id) "
        "INSERT INTO chat_side_questions (id, agent_id, user_id, session_id, reply_session_id, message_id, answer_id, "
        "question, expires_at, finished_at) SELECT q.id, %(agent)s, %(user)s, chat.id, chat.id, q.id, a.id, 'why?', "
        "now(), now() FROM chat, chat_messages q, chat_messages a "
        "WHERE q.content = '/btw why?' AND a.content = 'Because.'",
        {"agent": world.agent_id, "user": ana.id},
    )

    # When her recent messages are read.
    found = await context.recent_messages(world.agent_id, [ana.id])

    # Then only the ordinary message is there.
    assert [message.content for message in found[ana.id]] == ["report sent"]


async def test_company_objectives_keep_five_with_four_key_results_each_in_creation_order(broadcast_db: PersistenceDB):
    # Given six company objectives of five key results each, plus archived, personal and other-period objectives.
    world = await okr_world(broadcast_db)
    for index in range(6):
        objective_id = await objective(broadcast_db, world, None, owner_type="company", title=f"O{index}")
        for number in range(5):
            _ = await key_result(broadcast_db, objective_id, f"O{index}.KR{number}")
    _ = await objective(broadcast_db, world, None, owner_type="company", title="Archived", status="archived")
    _ = await objective(broadcast_db, world, (await member(broadcast_db, world.tenant_id)).id, title="Personal")
    _ = await objective(
        broadcast_db, world, None, owner_type="company", title="Old", period=(date(2025, 1, 1), date(2025, 3, 31))
    )

    # When the company's objectives for the period are read.
    found = await context.company_objectives(world.tenant_id, PERIOD)

    # Then five objectives come back with four key results each, in creation order.
    assert [item.title for item in found] == ["O0", "O1", "O2", "O3", "O4"]
    assert [kr.title for kr in found[0].key_results] == ["O0.KR0", "O0.KR1", "O0.KR2", "O0.KR3"]
    assert all(len(item.key_results) == 4 for item in found)


async def test_agent_objectives_name_the_objective_of_each_asked_agent_in_the_period(broadcast_db: PersistenceDB):
    # Given agents with an objective in the period, in another period, and none.
    world = await okr_world(broadcast_db)
    covered, older, bare = [await tracked_agent(broadcast_db, world, name) for name in ("A", "B", "C")]
    objective_id = await objective(broadcast_db, world, covered, owner_type="agent")
    _ = await objective(broadcast_db, world, older, owner_type="agent", period=(date(2025, 1, 1), date(2025, 3, 31)))

    # When the objectives of all three are asked for.
    found = await context.agent_objectives(world.tenant_id, [covered, older, bare], PERIOD)

    # Then only the agent with an objective in this period appears.
    assert found == {covered: objective_id}
