"""The scheduled collection through the real DingTalk and Slack senders: what each answer does to the ledger."""

from datetime import date

import httpx
import pytest
from tests.channel_wire_fixtures import (
    DINGTALK_ACK,
    SLACK_POSTED,
    configure_offline_providers,
    dingtalk,
    failing,
    reply,
    slack,
)
from tests.okr_collection_postgres_fixtures import (
    add_member,
    add_provider,
    add_tracked_agent,
    add_user,
    claim_firing,
    collection_world,
    deliveries,
    schema_db,
    take_over,
)
from tests.okr_collection_roster_fixtures import Read, add_agents, add_members, numbered_names, outsized, row_reads

from app.core.json_types import str_from_row, str_from_row_opt, uuid_from_row
from app.records.agent import AgentRecord
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.services import openclaw_routing
from app.services.okr_collection_run import CLAIM_BATCH
from app.services.trigger_runtime import okr
from app.services.trigger_runtime.executions import ExecutionLeaseLostError

__all__ = ["collection_world", "row_reads", "schema_db"]

DAY = date(2026, 12, 14)


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_offline_providers(monkeypatch)


async def test_a_dingtalk_request_that_may_have_been_delivered_is_never_sent_again_by_the_next_owner(
    collection_world, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = collection_world
    member = await add_member(world, "Dana", provider_id=await add_provider(world, "dingtalk"), external_id="dana")
    claim = await claim_firing(world, DAY)
    wire = dingtalk(monkeypatch, batchSend=failing(httpx.ReadTimeout))

    with pytest.raises(okr.CollectionUnresolvedError, match="1 uncertain"):
        await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    successor = await take_over(world, claim)
    with pytest.raises(okr.CollectionUnresolvedError, match="1 uncertain"):
        await okr.run_okr_firing(successor.trigger, guard=lambda: None)

    assert await deliveries(world, claim.execution_id) == [(member, "uncertain", 1)]
    assert wire.count("batchSend") == 1


async def test_a_dingtalk_refusal_is_sent_again_by_the_next_attempt(
    collection_world, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = collection_world
    member = await add_member(world, "Dana", provider_id=await add_provider(world, "dingtalk"), external_id="dana")
    claim = await claim_firing(world, DAY)
    wire = dingtalk(monkeypatch, batchSend=reply(403, {"code": "Forbidden.AccessDenied", "message": "no permission"}))

    with pytest.raises(okr.CollectionIncompleteError):
        await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    assert await deliveries(world, claim.execution_id) == [(member, "pending", 1)]
    wire.routes["batchSend"] = DINGTALK_ACK
    successor = await take_over(world, claim)
    await okr.run_okr_firing(successor.trigger, guard=lambda: None)

    assert await deliveries(world, claim.execution_id) == [(member, "sent", 2)]
    assert wire.count("batchSend") == 2


@pytest.mark.parametrize(
    ("error", "status", "unsettled"),
    [
        ("channel_not_found", "pending", okr.CollectionIncompleteError),
        ("internal_error", "uncertain", okr.CollectionUnresolvedError),
    ],
)
async def test_a_slack_ok_false_settles_the_recipient_by_what_it_proves(
    collection_world,
    monkeypatch: pytest.MonkeyPatch,
    error: str,
    status: str,
    unsettled: type[Exception],
) -> None:
    world = collection_world
    member = await add_member(world, "Dana", provider_id=await add_provider(world, "slack"), external_id="UDANA")
    claim = await claim_firing(world, DAY)
    wire = slack(monkeypatch, **{"chat.postMessage": reply(200, {"ok": False, "error": error})})

    with pytest.raises(unsettled):
        await okr.run_okr_firing(claim.trigger, guard=lambda: None)

    assert await deliveries(world, claim.execution_id) == [(member, status, 1)]
    assert wire.count("chat.postMessage") == 1


async def test_slack_posts_nothing_when_the_lease_lapses_while_the_dm_is_opened(
    collection_world, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = collection_world
    member = await add_member(world, "Dana", provider_id=await add_provider(world, "slack"), external_id="UDANA")
    claim = await claim_firing(world, DAY)
    wire = slack(monkeypatch)

    async def open_dm(_request: httpx.Request) -> httpx.Response:
        await world.db.execute(
            "UPDATE trigger_executions SET lease_expires_at = now() - interval '1 second' WHERE id = %(id)s",
            {"id": claim.execution_id},
        )
        return httpx.Response(200, json={"ok": True, "channel": {"id": "DDANA"}})

    wire.routes["conversations.open"] = open_dm

    with pytest.raises(ExecutionLeaseLostError):
        await okr.run_okr_firing(claim.trigger, guard=lambda: None)

    assert wire.count("chat.postMessage") == 0
    assert await deliveries(world, claim.execution_id) == [(member, "sending", 1)]


@pytest.mark.parametrize("kind", ["slack", "platform", "agent"])
async def test_a_reminder_through_the_real_sender_reads_only_its_own_recipient(
    collection_world, monkeypatch: pytest.MonkeyPatch, row_reads: list[Read], kind: str
) -> None:
    # Given thirty recipients of one kind, more than a batch holds, and the real sender for that kind
    world = collection_world
    if kind == "slack":
        recipients = await add_members(world, numbered_names(30), await add_provider(world, "slack"))
        _ = slack(monkeypatch)
    elif kind == "platform":
        recipients = [await add_member(world, name, user_id=await add_user(world, name)) for name in numbered_names(30)]
    else:
        recipients = await add_agents(world, numbered_names(30, "Agent"))

    async def prepare(*, agent: AgentRecord, content: str) -> PreparedOpenClawMessage:
        return PreparedOpenClawMessage(agent, content, "primary", "test-model", "test")

    monkeypatch.setattr(openclaw_routing, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(openclaw_routing, "_schedule_inbox_wake", lambda *_: None)
    claim = await claim_firing(world, DAY)
    row_reads.clear()
    # When the collection runs
    await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    # Then no statement handed Python more than a batch of rows, and every recipient was reminded once
    assert outsized(row_reads, CLAIM_BATCH) == []
    assert await deliveries(world, claim.execution_id) == [(recipient, "sent", 1) for recipient in recipients]


async def test_a_namesake_stops_the_reminder_wherever_it_sits_in_the_roster(
    collection_world, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given forty members on Slack, two members called Dana, a platform member whose name two users share and two Adas
    world = collection_world
    provider_id = await add_provider(world, "slack")
    singles = await add_members(world, numbered_names(40), provider_id)
    twins = [await add_member(world, "Dana", provider_id=provider_id, external_id=f"UDANA{n}") for n in (1, 2)]
    _ = await add_user(world, "Pia Platform")
    shared = await add_member(world, "Pia", user_id=await add_user(world, "Pia Platform"))
    adas = [await add_tracked_agent(world, "Ada"), await add_tracked_agent(world, "Ada")]
    claim = await claim_firing(world, DAY)
    wire = slack(monkeypatch)
    # When the collection runs
    await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    # Then each namesake is skipped as ambiguous, and the forty others are reached
    rows = await world.db.fetchall(
        "SELECT target_id, status, detail FROM okr_collection_deliveries WHERE execution_id = %s", (claim.execution_id,)
    )
    outcome = {
        uuid_from_row(row["target_id"]): (str_from_row(row["status"]), str_from_row_opt(row["detail"])) for row in rows
    }
    assert outcome == {
        **dict.fromkeys(singles, ("sent", None)),
        **dict.fromkeys([*twins, shared, *adas], ("ineligible", "ambiguous_name")),
    }
    assert wire.count("chat.postMessage") == 40


async def test_what_changes_after_planning_is_checked_again_before_each_reminder(
    collection_world, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given thirty members on Slack in one plan, and changes that land while the fifth reminder is posted
    world = collection_world
    provider_id = await add_provider(world, "slack")
    ids = await add_members(world, numbered_names(30), provider_id)
    claim = await claim_firing(world, DAY)
    wire = slack(monkeypatch)
    posts = 0

    async def change_the_audience(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        posts += 1
        if posts == 5:
            _ = await add_member(world, "Member 20", provider_id=provider_id, external_id="UNEW")
            await world.db.execute("DELETE FROM agent_relationships WHERE member_id = %s", (ids[22],))
            await world.db.execute("UPDATE org_members SET status = 'inactive' WHERE id = %s", (ids[24],))
            await world.db.execute("UPDATE org_members SET name = 'Member 28' WHERE id = %s", (ids[27],))
        return SLACK_POSTED(request)

    wire.routes["chat.postMessage"] = change_the_audience
    # When the collection runs, and runs again
    await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    await okr.run_okr_firing(claim.trigger, guard=lambda: None)
    # Then a namesake that joined, a removal, a departure and a rename each cost one reminder, for its own reason
    reasons = {20: "ambiguous_name", 22: "not_tracked", 24: "not_tracked", 27: "ambiguous_name", 28: "ambiguous_name"}
    assert await deliveries(world, claim.execution_id) == [
        (member, "ineligible" if index in reasons else "sent", 0 if index in reasons else 1)
        for index, member in enumerate(ids)
    ]
    details = await world.db.fetchall(
        "SELECT target_id, detail FROM okr_collection_deliveries WHERE execution_id = %s AND status = 'ineligible'",
        (claim.execution_id,),
    )
    assert {uuid_from_row(row["target_id"]): str_from_row(row["detail"]) for row in details} == {
        ids[index]: reason for index, reason in reasons.items()
    }
    assert wire.count("chat.postMessage") == 25
