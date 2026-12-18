from unittest.mock import AsyncMock

import httpx
import pytest
from tests.channel_submission_fixtures import channel_db, receipt_db
from tests.dingtalk_intake_fixtures import APP_KEY, DUE, LAPSE, DingTalkWorld, dingtalk_world

__all__ = ["channel_db", "dingtalk_world", "receipt_db"]

from app.dao import channel_config_dao
from app.dao.dingtalk_intake_dao import MAX_ATTEMPTS, dingtalk_intake_dao
from app.records.dingtalk_intake import MissingMedia
from app.services.channels import dingtalk_intake, dingtalk_media
from app.services.channels.media_limits import deadline_note
from app.services.storage_runtime.quota_errors import StorageAccountingUnavailableError, StorageQuotaExceededError


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE channel_configs SET app_id = 'other-app' WHERE id = %(id)s",
        'UPDATE channel_configs SET extra_config = \'{"connection_mode": "webhook"}\' WHERE id = %(id)s',
        "UPDATE channel_configs SET is_configured = false WHERE id = %(id)s",
    ],
)
async def test_a_channel_relinked_between_capture_and_claim_is_never_fetched_or_accepted(
    dingtalk_world: DingTalkWorld, change: str
):
    # Given: a captured message, and the channel then pointed at another DingTalk app or taken off the stream
    world = dingtalk_world
    await world.admit(await world.file())
    await world.change(change, {"id": world.config_id})
    # When
    await dingtalk_intake.run_pass()
    # Then: the intake fails closed; DingTalk was not contacted and nothing was accepted
    row = await world.intake()
    assert (row["phase"], row["reason"], row["event_kept"]) == ("failed", "channel_changed", False)
    assert world.host.requests == []
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}


async def test_a_secret_rotated_under_the_same_app_finishes_with_the_new_credentials(dingtalk_world: DingTalkWorld):
    # Given: a captured message, and the app secret then rotated
    world = dingtalk_world
    await world.admit(await world.file())
    config = await channel_config_dao.get(world.config_id)
    assert config is not None
    _ = await channel_config_dao.update(db_obj=config, obj_in={"app_secret": "rotated-secret"})
    # When
    await dingtalk_intake.run_pass()
    # Then: the same app's message is accepted, fetched with the credentials the channel holds now
    assert world.token.await_args is not None
    assert world.token.await_args.args == (APP_KEY, "rotated-secret")
    assert (await world.intake())["phase"] == "accepted"
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}


async def test_dropped_downloads_are_retried_and_the_last_attempt_accepts_without_the_file(
    dingtalk_world: DingTalkWorld,
):
    # Given: a rich text message with two images, the second of which DingTalk's file host keeps dropping
    world = dingtalk_world
    content = {"richText": [{"downloadCode": "img-1"}, {"downloadCode": "img-2"}]}
    await world.admit(await world.delivery("richText", "native-2", content, media=("img-1", "img-2")))
    world.host.files["img-1"] = lambda: httpx.Response(200, content=b"first image")

    def drops() -> httpx.Response:
        raise httpx.ReadError("connection reset")

    world.host.files["img-2"] = drops
    # When: every attempt but the last loses the second image
    for attempt in range(1, MAX_ATTEMPTS):
        await dingtalk_intake.run_pass()
        # Then: the first image stays confirmed, the retry is scheduled, and the row names the failure by type only
        row = await world.intake()
        assert (row["phase"], row["attempts"], row["confirmed"], row["reason"], row["claimed"]) == (
            "pending",
            attempt,
            1,
            "ReadError",
            False,
        )
        assert (await world.counts())["receipts"] == 0
        await world.change(DUE)
    await dingtalk_intake.run_pass()
    # Then: the last attempt accepts the message without the dropped image, noting it, and never re-fetches the first
    row = await world.intake()
    assert (row["phase"], row["reason"]) == ("accepted", "accepted")
    assert world.host.downloads() == ["img-1", *["img-2"] * MAX_ATTEMPTS]
    (saved,) = await world.transcript()
    head, tail = deadline_note("\0").split("\0")
    assert saved.count("[file:") == 1
    assert head in saved
    assert tail in saved
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}


async def test_a_storage_quota_failure_settles_the_intake_and_is_never_noted_as_a_missed_download(
    dingtalk_world: DingTalkWorld, monkeypatch
):
    # Given: a captured file message and an agent whose storage allowance is spent
    world = dingtalk_world
    await world.admit(await world.file())
    monkeypatch.setattr(
        dingtalk_media, "store_agent_upload", AsyncMock(side_effect=StorageQuotaExceededError(100, 90, 20))
    )
    # When
    await dingtalk_intake.run_pass()
    # Then: the failure is terminal on its own code, and the message was not accepted with a note
    row = await world.intake()
    assert (row["phase"], row["reason"], row["attempts"], row["event_kept"]) == (
        "failed",
        "storage_quota_exceeded",
        1,
        False,
    )
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}


async def test_a_temporarily_unavailable_store_is_retried_not_settled(dingtalk_world: DingTalkWorld, monkeypatch):
    # Given: a captured file message and storage accounting that is briefly down
    world = dingtalk_world
    await world.admit(await world.file())
    monkeypatch.setattr(
        dingtalk_media, "store_agent_upload", AsyncMock(side_effect=StorageAccountingUnavailableError())
    )
    # When
    await dingtalk_intake.run_pass()
    # Then: the intake waits for its next attempt
    row = await world.intake()
    assert (row["phase"], row["reason"], row["attempts"], row["claimed"]) == (
        "pending",
        "storage_accounting_unavailable",
        1,
        False,
    )


async def test_an_intake_past_its_lifetime_expires_without_being_fetched(dingtalk_world: DingTalkWorld):
    # Given: a captured message that nothing claimed before its lifetime ran out
    world = dingtalk_world
    await world.admit(await world.file())
    await world.change("UPDATE dingtalk_media_intakes SET expires_at = now() - interval '1 second'")
    # When
    await dingtalk_intake.run_pass()
    # Then: it is expired and shed, not fetched
    row = await world.intake()
    assert (row["phase"], row["reason"], row["event_kept"]) == ("expired", "intake_expired", False)
    assert world.host.requests == []


async def test_work_that_spent_every_attempt_is_failed_rather_than_claimed_again(dingtalk_world: DingTalkWorld):
    # Given: a message whose owner died during the last attempt
    world = dingtalk_world
    await world.admit(await world.file())
    await world.change(
        "UPDATE dingtalk_media_intakes SET attempts = %(attempts)s, claim_token = gen_random_uuid(), "
        "lease_expires_at = now() - interval '1 second'",
        {"attempts": MAX_ATTEMPTS},
    )
    # When
    await dingtalk_intake.run_pass()
    # Then
    row = await world.intake()
    assert (row["phase"], row["reason"]) == ("failed", "attempts_exhausted")
    assert world.host.requests == []


async def test_a_stale_claim_cannot_confirm_retry_or_settle_once_a_replacement_holds_the_row(
    dingtalk_world: DingTalkWorld,
):
    # Given: a first owner whose lease lapsed and a replacement that claimed the row
    world = dingtalk_world
    await world.admit(await world.file())
    first = await dingtalk_intake_dao.claim()
    assert first is not None
    await world.change(LAPSE)
    second = await dingtalk_intake_dao.claim()
    assert second is not None
    assert (second.attempts, second.claim_token != first.claim_token) == (2, True)
    # When: the first owner reports late
    stale = [
        await dingtalk_intake_dao.confirm_media(first, MissingMedia(ordinal=0, read=0)),
        await dingtalk_intake_dao.retry(first, "late"),
        await dingtalk_intake_dao.settle(first, "accepted", "accepted"),
    ]
    # Then: none of it applies, and the replacement still can
    assert stale == [False, False, False]
    row = await world.intake()
    assert (row["phase"], row["confirmed"], row["claimed"]) == ("pending", 0, True)
    assert await dingtalk_intake_dao.confirm_media(second, MissingMedia(ordinal=0, read=0)) is True
    assert await dingtalk_intake_dao.settle(second, "accepted", "accepted") is True
    assert (await world.intake())["phase"] == "accepted"
