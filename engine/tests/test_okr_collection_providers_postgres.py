"""The scheduled collection through the real DingTalk and Slack senders: what each answer does to the ledger."""

from datetime import date

import httpx
import pytest
from tests.channel_wire_fixtures import DINGTALK_ACK, configure_offline_providers, dingtalk, failing, reply, slack
from tests.okr_collection_postgres_fixtures import (
    add_member,
    add_provider,
    claim_firing,
    collection_world,
    deliveries,
    schema_db,
    take_over,
)

from app.services.trigger_runtime import okr
from app.services.trigger_runtime.executions import ExecutionLeaseLostError

__all__ = ["collection_world", "schema_db"]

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
