"""The persisted checkpoint and backlog hold only while the compared value, claim and wake are current."""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from uuid import UUID, uuid4

import anyio
import httpx
import pytest

from app.config import get_settings
from app.core.domain.channels import ChannelType
from app.dao.channel_config_dao import channel_config_dao
from app.dao.wecom_kf_cursor_dao import WeComKFCursorKey, wecom_kf_cursor_dao
from app.db.errors import PoolCheckoutTimeoutError
from app.db.session import transaction
from app.records.channel_config import ChannelConfigRecord
from app.services.channels import wecom_kf, wecom_kf_worker
from app.services.channels.media_limits import deadline_note
from app.services.channels.submissions import AcceptedChannelEvent, ChannelEvent
from test_chat_submission_postgres import ReceiptDatabase
from wecom_kf_fixtures import Gate, KFWorld, image, kf_world, page, pooled_database, receipt_database, text

__all__ = ["kf_world", "pooled_database", "receipt_database"]


async def insert_config(db: ReceiptDatabase) -> UUID:
    config_id = uuid4()
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO channel_configs (id, agent_id, channel_type, is_configured, is_connected) "
            "VALUES (%(id)s, %(agent)s, 'wecom', true, false)",
            {"id": config_id, "agent": db.agent.id},
        )
    return config_id


async def test_kf_cursor_is_fenced_scoped_expiring_and_removed_with_config(pooled_database: ReceiptDatabase) -> None:
    db = pooled_database
    config_id = await insert_config(db)
    key = WeComKFCursorKey(config_id, "corp", "")
    assert await wecom_kf_cursor_dao.read(key) is None
    assert not await wecom_kf_cursor_dao.compare_and_set(key, "not-present", "ignored")
    tokens = ("first", "second")
    settled = await asyncio.gather(*(wecom_kf_cursor_dao.compare_and_set(key, None, item) for item in tokens))
    assert sorted(settled) == [False, True]
    winner = tokens[settled.index(True)]
    assert await wecom_kf_cursor_dao.read(key) == winner
    assert await wecom_kf_cursor_dao.compare_and_set(key, winner, "third")
    assert not await wecom_kf_cursor_dao.compare_and_set(key, winner, "regression")
    assert await wecom_kf_cursor_dao.read(WeComKFCursorKey(config_id, "corp", "other")) is None
    assert await wecom_kf_cursor_dao.read(WeComKFCursorKey(config_id, "other", "")) is None
    async with transaction(db.first):
        await db.first.execute("UPDATE wecom_kf_cursors SET updated_at = now() - INTERVAL '3 days 1 minute'")
    assert await wecom_kf_cursor_dao.read(key) is None
    assert not await wecom_kf_cursor_dao.compare_and_set(key, "third", "old-owner")
    assert await wecom_kf_cursor_dao.compare_and_set(key, None, "fresh")
    assert await wecom_kf_cursor_dao.read(key) == "fresh"
    async with transaction(db.first):
        await db.first.execute("DELETE FROM channel_configs WHERE id = %(id)s", {"id": config_id})
        assert await db.first.fetchval("SELECT count(*) FROM wecom_kf_cursors") == 0


async def test_backlog_wakes_are_fenced_scoped_and_removed_with_config(pooled_database: ReceiptDatabase) -> None:
    db = pooled_database
    config_id = await insert_config(db)
    key, other = WeComKFCursorKey(config_id, "corp", "kf"), WeComKFCursorKey(config_id, "corp", "other")
    await wecom_kf_cursor_dao.wake(key)
    await wecom_kf_cursor_dao.wake(other)
    claims = {claim.key.open_kfid: claim for claim in await wecom_kf_cursor_dao.claim(10, 60)}
    assert sorted(claims) == ["kf", "other"]
    assert [(claim.wake, claim.expired) for claim in claims.values()] == [(1, False), (1, False)]
    assert await wecom_kf_cursor_dao.claim(10, 60) == []
    # A notification during the pass outlives the pass that started before it; the other account settles alone.
    await wecom_kf_cursor_dao.wake(key)
    await wecom_kf_cursor_dao.settle(claims["kf"])
    await wecom_kf_cursor_dao.settle(claims["other"])
    async with transaction(db.first):
        rows = await db.first.fetchall("SELECT open_kfid, wake, claim_token FROM wecom_kf_backlog")
    assert [(row["open_kfid"], row["wake"], row["claim_token"]) for row in rows] == [("kf", 2, None)]
    (lapsed,) = await wecom_kf_cursor_dao.claim(10, 60)
    assert lapsed.wake == 2
    async with transaction(db.first):
        await db.first.execute("UPDATE wecom_kf_backlog SET lease_until = statement_timestamp() - INTERVAL '1 second'")
    (current,) = await wecom_kf_cursor_dao.claim(10, 60)
    assert current.token != lapsed.token
    # The owner whose lease lapsed can no longer settle, resume, retry or throttle the account.
    await wecom_kf_cursor_dao.settle(lapsed)
    await wecom_kf_cursor_dao.resume(lapsed, 0)
    await wecom_kf_cursor_dao.retry(lapsed)
    await wecom_kf_cursor_dao.throttle(lapsed, 60)
    async with transaction(db.first):
        row = await db.first.fetchone("SELECT claim_token, attempts, throttled_until FROM wecom_kf_backlog")
    assert row is not None
    assert (row["claim_token"], row["attempts"], row["throttled_until"]) == (current.token, 0, None)
    await wecom_kf_cursor_dao.settle(current)
    await wecom_kf_cursor_dao.wake(key)
    async with transaction(db.first):
        await db.first.execute("UPDATE wecom_kf_backlog SET woken_at = now() - INTERVAL '3 days 1 minute'")
    (stale,) = await wecom_kf_cursor_dao.claim(10, 60)
    assert stale.expired
    async with transaction(db.first):
        await db.first.execute("DELETE FROM channel_configs WHERE id = %(id)s", {"id": config_id})
        assert await db.first.fetchval("SELECT count(*) FROM wecom_kf_backlog") == 0


async def test_callback_cancelled_mid_page_leaves_work_even_without_a_checkpoint(kf_world: KFWorld) -> None:
    world = kf_world
    world.pages[("kf", "")] = page("end", text("first"), image("photo"), text("last"))
    gate = world.media_gates["media-photo"] = Gate()
    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(world.callback)
            await gate.entered.wait()
            group.cancel_scope.cancel()
    assert (await world.accepted(), await world.cursor()) == (["first"], None)
    assert len(await world.backlog()) == 1
    await wecom_kf_worker.run_pass()
    assert (await world.accepted(), await world.cursor(), await world.backlog()) == (
        ["first", "last", "photo"],
        "end",
        [],
    )


async def test_quiet_inbox_drains_after_a_budget_stop_and_an_interrupted_pass(kf_world: KFWorld) -> None:
    world = kf_world
    world.pages = {
        ("kf", ""): page("p1", text("m1"), text("m2"), more=True),
        ("kf", "p1"): page("p2", image("m3"), text("m4"), more=True),
        ("kf", "p2"): page("p3", more=True),
        ("kf", "p3"): page("p4", image("m5"), text("m6")),
    }
    # The callback's image download runs into its budget: page one is saved and the rest is left as backlog.
    world.clock_after_media["media-m3"] = get_settings().WECOM_KF_CALLBACK_BUDGET_SECONDS - 0.1
    assert (await world.callback()).status_code == 200
    assert (await world.accepted(), await world.cursor()) == (["m1", "m2", "m3"], "p1")
    assert [(row["wake"], row["claim_token"]) for row in await world.backlog()] == [(1, None)]
    # No customer writes again. The first resumed pass is interrupted inside a slow image download.
    gate = world.media_gates["media-m5"] = Gate()
    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(wecom_kf_worker.run_pass)
            await gate.entered.wait()
            group.cancel_scope.cancel()
    assert (await world.accepted(), await world.cursor()) == (["m1", "m2", "m3", "m4"], "p1")
    # After a restart the lapsed claim is taken again and the account is read to the end.
    await world.sql("UPDATE wecom_kf_backlog SET lease_until = statement_timestamp() - INTERVAL '1 second'")
    await wecom_kf_worker.run_pass()
    assert (await world.accepted(), await world.cursor(), await world.backlog()) == (
        ["m1", "m2", "m3", "m4", "m5", "m6"],
        "p4",
        [],
    )
    contents = [
        str(row["content"]) for row in await world.rows("SELECT content FROM chat_messages WHERE role = 'user'")
    ]
    assert sum(deadline_note("image.jpg") in content for content in contents) == 1
    assert sum("[file:" in content for content in contents) == 1
    assert world.media_requests == ["media-m3", "media-m5", "media-m5"]
    resumed = world.requests[2:]
    assert [request["cursor"] for request in resumed] == ["p1", "p2", "p3", "p1", "p2", "p3"]
    assert all("token" not in request and request["limit"] == 20 for request in resumed)
    assert world.holding == [False] * len(world.requests)


async def test_competing_callbacks_and_a_late_wake_neither_rewind_nor_clear_the_backlog(
    kf_world: KFWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = kf_world
    world.pages = {
        ("kf", "p2"): page("p3", more=True),
        ("kf", "p3"): page("p4", text("m5"), text("m6")),
        ("kf", "p4"): page("p5", text("m7")),
        ("kf", "p5"): page("p5"),
    }
    assert await wecom_kf_cursor_dao.compare_and_set(world.key(), None, "p2")
    await wecom_kf_cursor_dao.wake(world.key())
    gate = world.sync_gates["p3"] = Gate()
    load = channel_config_dao.get_for_agent

    async def slow_load(*, agent_id: UUID, channel_type: ChannelType) -> ChannelConfigRecord | None:
        loaded = await load(agent_id=agent_id, channel_type=channel_type)
        world.now += get_settings().WECOM_KF_CALLBACK_BUDGET_SECONDS
        return loaded

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(wecom_kf_worker.run_pass)
            await gate.entered.wait()
            # While the resumed pass waits on its last page, two callbacks drain past it and a third runs out of time.
            assert [(await world.callback(notice)).status_code for notice in ("one", "two")] == [200, 200]
            monkeypatch.setattr(channel_config_dao, "get_for_agent", slow_load)
            assert (await world.callback("late")).status_code == 200
            gate.release.set()
    assert await world.cursor() == "p5"
    assert [(row["wake"], row["claim_token"], row["due_in"] <= 0) for row in await world.backlog()] == [(2, None, True)]
    await wecom_kf_worker.run_pass()
    assert (await world.accepted(), await world.cursor(), await world.backlog()) == (["m5", "m6", "m7"], "p5", [])
    assert [request["cursor"] for request in world.requests if "token" not in request] == ["p2", "p3", "p5"]


async def test_throttled_failing_retired_and_expired_backlogs_are_not_retried_as_fresh_work(
    kf_world: KFWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = kf_world
    for kf, corp in (("kf-retired", "old-corp"), ("kf-old", "corp"), ("kf-busy", "corp"), ("kf-same", "corp")):
        await wecom_kf_cursor_dao.wake(world.key(kf, corp))
    await wecom_kf_cursor_dao.wake(world.key("kf-broken"))
    assert await wecom_kf_cursor_dao.compare_and_set(world.key("kf-busy"), None, "stale")
    await world.sql(
        "UPDATE wecom_kf_backlog SET due_at = statement_timestamp() - make_interval(secs => CASE open_kfid "
        "WHEN 'kf-retired' THEN 50 WHEN 'kf-old' THEN 40 WHEN 'kf-busy' THEN 30 WHEN 'kf-same' THEN 20 ELSE 10 END), "
        "woken_at = CASE WHEN open_kfid = 'kf-old' THEN now() - INTERVAL '3 days 1 minute' ELSE woken_at END"
    )
    await world.sql("UPDATE wecom_kf_cursors SET updated_at = now() - INTERVAL '3 days 1 minute'")
    world.failures = {"kf-busy": httpx.Response(200, json={"errcode": 45009}), "kf-broken": httpx.Response(502)}
    for _ in range(3):
        await wecom_kf_worker.run_pass()
    # One tokenless read per pass with work: the throttled corp is not read again and nothing is due after it.
    assert world.requests == [
        {"limit": 20, "cursor": "", "open_kfid": "kf-busy"},
        {"limit": 20, "cursor": "", "open_kfid": "kf-broken"},
    ]
    rows = {str(row["open_kfid"]): row for row in await world.backlog()}
    assert sorted(rows) == ["kf-broken", "kf-busy", "kf-same"]
    for kf in ("kf-busy", "kf-same"):
        assert (rows[kf]["attempts"], rows[kf]["claim_token"]) == (0, None)
        assert 55 < rows[kf]["throttled_for"] <= rows[kf]["due_in"] + 0.01
    assert rows["kf-broken"]["attempts"] == 1
    assert 3 < rows["kf-broken"]["due_in"] <= 5
    # A fresh notification is new work, but it never reads a throttled account early.
    for kf in ("kf-busy", "kf-broken"):
        await wecom_kf_cursor_dao.wake(world.key(kf))
    rows = {str(row["open_kfid"]): row for row in await world.backlog()}
    assert rows["kf-busy"]["due_in"] > 55
    assert (rows["kf-broken"]["attempts"], rows["kf-broken"]["due_in"] <= 0) == (0, True)

    # A database failure inside acceptance escapes the pass and leaves the claim to its lease.
    async def unavailable(_event: ChannelEvent) -> AcceptedChannelEvent:
        raise PoolCheckoutTimeoutError("pool exhausted")

    world.failures.clear()
    world.pages[("kf-broken", "")] = page("next", text("m1", "kf-broken"))
    monkeypatch.setattr(wecom_kf, "accept_channel_event", unavailable)
    with pytest.raises(PoolCheckoutTimeoutError):
        await wecom_kf_worker.run_pass()
    rows = {str(row["open_kfid"]): row for row in await world.backlog()}
    assert rows["kf-broken"]["claim_token"] is not None


@pytest.mark.parametrize(
    ("retry_after", "wait"), [("120", 120), ("5", 60), ("soon", 60), (None, 60), ("http-date", 180)]
)
async def test_an_http_429_waits_for_retry_after_across_a_restart_and_a_notification(
    kf_world: KFWorld, retry_after: str | None, wait: int
) -> None:
    world = kf_world
    for kf in ("kf-a", "kf-b"):
        await wecom_kf_cursor_dao.wake(world.key(kf))
    await world.sql(
        "UPDATE wecom_kf_backlog SET due_at = statement_timestamp() - make_interval(secs => "
        "CASE WHEN open_kfid = 'kf-a' THEN 2 ELSE 1 END)"
    )
    if retry_after == "http-date":
        retry_after = format_datetime(datetime.now(UTC) + timedelta(seconds=wait), usegmt=True)
    world.failures["kf-a"] = httpx.Response(429, headers={} if retry_after is None else {"Retry-After": retry_after})
    await wecom_kf_worker.run_pass()
    rows = await world.backlog()
    assert [(row["open_kfid"], row["attempts"], row["claim_token"]) for row in rows] == [
        ("kf-a", 0, None),
        ("kf-b", 0, None),
    ]
    assert all(wait - 5 < row["throttled_for"] <= wait < row["due_in"] + 5 for row in rows)
    # Neither the next pass of a restarted worker nor a fresh notification reads the corporation before then.
    await wecom_kf_cursor_dao.wake(world.key("kf-a"))
    await wecom_kf_worker.run_pass()
    assert world.requests == [{"limit": 20, "cursor": "", "open_kfid": "kf-a"}]
    assert all(row["due_in"] > wait - 5 for row in await world.backlog())


@pytest.mark.parametrize(
    "refusal",
    [lambda: httpx.Response(200, json={"errcode": 45009}), lambda: httpx.Response(429)],
    ids=["errcode-45009", "http-429"],
)
async def test_a_provider_answering_one_tokenless_page_per_interval_still_drains(
    kf_world: KFWorld, refusal: Callable[[], httpx.Response]
) -> None:
    world = kf_world
    world.pages = {
        ("kf", ""): page("p1", text("m1"), more=True),
        ("kf", "p1"): page("p2", text("m2"), more=True),
        ("kf", "p2"): page("p3", text("m3")),
    }
    world.refusal = refusal
    await wecom_kf_cursor_dao.wake(world.key())
    # Each interval reads one page before the refusal; saving it lets the next interval read the page after it.
    for accepted, saved in ((["m1"], "p1"), (["m1", "m2"], "p2")):
        world.allowance = 1
        await wecom_kf_worker.run_pass()
        assert (await world.accepted(), await world.cursor()) == (accepted, saved)
        assert [(row["attempts"], row["claim_token"], row["due_in"] > 55) for row in await world.backlog()] == [
            (0, None, True)
        ]
        await world.sql(
            "UPDATE wecom_kf_backlog SET due_at = statement_timestamp(), throttled_until = statement_timestamp()"
        )
    world.allowance = 1
    await wecom_kf_worker.run_pass()
    assert (await world.accepted(), await world.cursor(), await world.backlog()) == (["m1", "m2", "m3"], "p3", [])
    assert [request["cursor"] for request in world.requests] == ["", "p1", "p1", "p2", "p2"]


async def test_a_message_naming_no_account_belongs_to_the_account_pulled(kf_world: KFWorld) -> None:
    world = kf_world
    unnamed = {name: value for name, value in text("same").items() if name != "open_kfid"}
    for kf in ("kf-a", "kf-b"):
        world.pages[(kf, "")] = page("end", unnamed)
        await wecom_kf_cursor_dao.wake(world.key(kf))
    await wecom_kf_worker.run_pass()
    receipts = await world.rows("SELECT event_key FROM channel_event_receipts WHERE config_id = %(config)s")
    assert sorted(json.loads(str(row["event_key"])) for row in receipts) == [
        ["corp", "kf-a", "same"],
        ["corp", "kf-b", "same"],
    ]
    assert (await world.cursor("kf-a"), await world.cursor("kf-b"), await world.backlog()) == ("end", "end", [])


async def test_a_page_carrying_another_accounts_message_is_refused_without_advancing(kf_world: KFWorld) -> None:
    world = kf_world
    world.pages[("kf", "")] = page("end", text("own"), text("stray", "kf-other"))
    assert (await world.callback()).status_code == 503
    await wecom_kf_worker.run_pass()
    assert (await world.accepted(), await world.cursor(), await world.cursor("kf-other")) == ([], None, None)
    assert [(row["open_kfid"], row["attempts"]) for row in await world.backlog()] == [("kf", 1)]


async def test_a_configuration_that_is_no_longer_wecom_is_dropped_without_a_read(kf_world: KFWorld) -> None:
    world = kf_world
    async with transaction(world.db.first):
        other = await channel_config_dao.create(
            obj_in={
                "agent_id": world.config.agent_id,
                "channel_type": "discord",
                "app_id": "corp",
                "app_secret": "secret",
                "is_configured": True,
                "is_connected": False,
            }
        )
    await wecom_kf_cursor_dao.wake(WeComKFCursorKey(other.id, "corp", "kf"))
    await wecom_kf_worker.run_pass()
    assert world.requests == []
    assert await world.rows("SELECT 1 FROM wecom_kf_backlog WHERE channel_config_id = %(other)s", other=other.id) == []
