import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import anyio
import httpx
import pytest
from tests.channel_media_fixtures import HANG_GUARD_SECONDS, FakeClock, StalledStream
from tests.channel_submission_fixtures import channel_db, receipt_db
from tests.discord_intake_fixtures import DUE, TOKEN, DiscordWorld, accepted, discord_world, snowflake

__all__ = ["channel_db", "discord_world", "receipt_db"]

from app.dao.discord_intake_dao import MAX_ATTEMPTS, discord_intake_dao
from app.services.channels import discord_intake, discord_media
from app.services.channels.media_limits import deadline_note
from app.services.storage_runtime.quota_errors import StorageQuotaError


@pytest.mark.parametrize(("answer", "phase"), [(400, "accepted"), (404, "refused")])
async def test_a_lost_deferral_response_is_reconciled_before_any_download(discord_world: DiscordWorld, answer, phase):
    # Given: Discord's answer to the deferral is lost
    world = discord_world
    world.host.callbacks = [
        httpx.ReadTimeout("lost"),
        httpx.Response(answer, json={"code": 40060 if answer == 400 else 10062}),
    ]
    response = await world.post(world.interaction([world.attachment("report.docx")]))
    # Then: the work is kept for reconciliation, free for a worker at once
    assert (response.status_code, response.content) == (202, b"")
    row = await world.intake()
    assert (row["phase"], row["claimed"], row["due"], row["token_kept"]) == ("recorded", False, True, True)
    # When: a worker asks Discord again
    await discord_intake.run_pass()
    # Then: an acknowledged interaction is completed and an unknown one ends refused without a download
    row = await world.intake()
    assert (row["phase"], row["token_kept"]) == (phase, False)
    assert len(world.host.downloads()) == (1 if phase == "accepted" else 0)
    assert (await world.counts())["messages"] == (1 if phase == "accepted" else 0)


async def test_a_refused_deferral_answers_502_and_ends_the_intake(discord_world: DiscordWorld):
    world = discord_world
    world.host.callbacks = [httpx.Response(400, json={"code": 50035})]
    body = world.interaction([world.attachment("report.docx")])
    response = await world.post(body)
    assert response.status_code == 502
    assert TOKEN not in response.text
    row = await world.intake()
    assert (row["phase"], row["reason"], row["token_kept"], row["event_kept"]) == (
        "refused",
        "deferral_refused",
        False,
        False,
    )
    await discord_intake.run_pass()
    assert world.host.downloads() == []
    assert world.host.callback_count() == 1
    # When: the same interaction is delivered again
    again = await world.post(body)
    # Then: it gets the same refusal, never a 202, and Discord hears nothing more
    assert again.status_code == 502
    assert (world.host.callback_count(), (await world.intake())["phase"]) == (1, "refused")


async def test_a_failing_host_is_retried_with_confirmed_files_kept_then_left_out_with_a_note(
    discord_world: DiscordWorld, monkeypatch
):
    # Given: two files; the second host stalls, then fails, then stalls again
    world = discord_world
    monkeypatch.setattr(discord_intake, "FETCH_WINDOW_SECONDS", 0.2)
    first, second = world.attachment("report0.docx", 11), world.attachment("report1.docx", 12)
    answers = [
        lambda: httpx.Response(200, stream=StalledStream()),
        lambda: httpx.Response(503),
        lambda: httpx.Response(200, stream=StalledStream()),
    ]
    world.host.files[world.path(second)] = lambda: answers.pop(0)()
    assert (await world.post(world.interaction([first, second]))).status_code == 202
    # When: two ordinary attempts fail on the second file
    for _ in range(2):
        await discord_intake.run_pass()
        row = await world.intake()
        assert (row["phase"], row["claimed"], row["due"], row["confirmed"]) == ("deferred", False, False, 1)
        await world.change(DUE)
    # And: the last attempt fails the same way
    await world.change("UPDATE discord_interaction_intakes SET attempts = %(n)s", {"n": MAX_ATTEMPTS - 1})
    await discord_intake.run_pass()
    # Then: the first file was fetched once, and the request was accepted with a note for the second
    assert world.host.downloads().count(world.path(first)) == 1
    assert world.host.downloads().count(world.path(second)) == 3
    assert await world.transcript() == accepted("[file: workspace/uploads/report0.docx]", deadline_note("report1.docx"))
    assert (await world.intake())["phase"] == "accepted"


@pytest.mark.parametrize("cause", ["link_expired", "cdn_gone"])
async def test_an_expired_attachment_link_is_left_out_with_a_note(discord_world: DiscordWorld, cause):
    world = discord_world
    past = datetime.now(UTC) - timedelta(minutes=1)
    attachment = world.attachment("report.docx", expires=past if cause == "link_expired" else None)
    world.host.files[world.path(attachment)] = lambda: httpx.Response(404)
    assert (await world.post(world.interaction([attachment]))).status_code == 202
    await discord_intake.run_pass()
    assert await world.transcript() == accepted(discord_intake.expired_note("report.docx"))
    assert len(world.host.downloads()) == (0 if cause == "link_expired" else 1)


async def test_an_interaction_past_its_token_lifetime_ends_expired_without_downloading(discord_world: DiscordWorld):
    world = discord_world
    assert (await world.post(world.interaction([world.attachment("report.docx")]))).status_code == 202
    await world.change("UPDATE discord_interaction_intakes SET expires_at = now() - interval '1 second'")
    await discord_intake.run_pass()
    row = await world.intake()
    assert (row["phase"], row["reason"], row["event_kept"], row["confirmed"]) == (
        "expired",
        "interaction_expired",
        False,
        0,
    )
    assert world.host.downloads() == []


async def test_a_full_workspace_ends_the_intake_with_its_reason(discord_world: DiscordWorld, monkeypatch):
    world = discord_world
    monkeypatch.setattr(
        discord_media, "store_agent_upload_source", AsyncMock(side_effect=StorageQuotaError("quota-canary"))
    )
    assert (await world.post(world.interaction([world.attachment("report.docx")]))).status_code == 202
    await discord_intake.run_pass()
    row = await world.intake()
    assert (row["phase"], row["reason"]) == ("failed", "StorageQuotaError")
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}


@pytest.mark.parametrize(
    "rejection",
    [
        "foreign_host",
        "mismatched_id",
        "expired_interaction",
        "missing_token",
        "missing_object",
        "swapped_object",
        "other_application",
    ],
)
async def test_a_rejected_attachment_command_records_nothing_and_never_defers(discord_world: DiscordWorld, rejection):
    world = discord_world
    attachment = world.attachment("report.docx")
    interaction_id = snowflake()
    match rejection:
        case "foreign_host":
            attachment["url"] = str(attachment["url"]).replace("cdn.discordapp.com", "cdn.example.com")
        case "mismatched_id":
            attachment["id"] = "99"
        case "expired_interaction":
            interaction_id = snowflake(datetime.now(UTC) - timedelta(minutes=16))
        case _:
            pass
    native = json.loads(world.interaction([attachment], interaction_id=interaction_id))
    resolved = native["data"]["resolved"]["attachments"]
    match rejection:
        case "missing_token":
            del native["token"]
        case "missing_object":
            resolved.clear()
        case "swapped_object":
            # Option 11 resolves to attachment 12, whose own CDN URL is valid.
            resolved["11"] = world.attachment("other.docx", 12)
        case "other_application":
            native["application_id"] = "760000000000000004"
        case _:
            pass
    response = await world.post(json.dumps(native).encode())
    assert response.status_code == 400
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 0}
    assert world.host.requests == []


async def test_work_abandoned_on_its_last_attempt_ends_failed_without_a_download(discord_world: DiscordWorld):
    # Given: an acknowledged command whose last owner died holding the claim
    world = discord_world
    assert (await world.post(world.interaction([world.attachment("report.docx")]))).status_code == 202
    await world.change(
        "UPDATE discord_interaction_intakes SET attempts = %(n)s, claim_token = gen_random_uuid(), "
        "lease_expires_at = now() - interval '1 second'",
        {"n": MAX_ATTEMPTS},
    )
    # When
    await discord_intake.run_pass()
    # Then: the sweep ends it with its reason and nothing else is fetched or accepted
    row = await world.intake()
    assert (row["phase"], row["reason"], row["event_kept"], row["claimed"]) == (
        "failed",
        "attempts_exhausted",
        False,
        False,
    )
    assert world.host.downloads() == []
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}


def _record_taking(clock: FakeClock, seconds: float, monkeypatch) -> None:
    """Make recording the intake take ``seconds`` of the initial response window."""
    record = discord_intake_dao.record

    async def slow(intake):
        recorded = await record(intake)
        clock.advance(seconds)
        return recorded

    monkeypatch.setattr(discord_intake_dao, "record", slow)


async def test_database_work_spends_the_initial_window_and_a_late_deferral_is_never_sent(
    discord_world: DiscordWorld, monkeypatch
):
    # Given: recording the command uses up Discord's whole window, counted from the webhook's entry
    world = discord_world
    clock = FakeClock()
    monkeypatch.setattr(discord_intake, "clock", clock)
    _record_taking(clock, discord_intake.INITIAL_RESPONSE_SECONDS, monkeypatch)
    # When
    response = await world.post(world.interaction([world.attachment("report.docx")]))
    # Then: no deferral went out; the work waits, unclaimed, for a worker to reconcile it
    assert (response.status_code, response.content) == (202, b"")
    assert world.host.callback_count() == 0
    row = await world.intake()
    assert (row["phase"], row["claimed"], row["due"], row["token_kept"]) == ("recorded", False, True, True)
    # When: the worker asks Discord, which never saw a deferral in time
    world.host.callbacks.append(httpx.Response(404, json={"code": 10062}))
    await discord_intake.run_pass()
    # Then: the intake ends refused without a download
    assert ((await world.intake())["phase"], world.host.downloads()) == ("refused", [])


async def test_a_stalled_deferral_is_cut_off_when_the_window_closes(discord_world: DiscordWorld, monkeypatch):
    # Given: recording leaves a sliver of the window, and discord.com accepts the request and never answers
    world = discord_world
    clock = FakeClock()
    monkeypatch.setattr(discord_intake, "clock", clock)
    _record_taking(clock, discord_intake.INITIAL_RESPONSE_SECONDS - 0.05, monkeypatch)

    async def stall() -> None:
        with anyio.fail_after(HANG_GUARD_SECONDS):
            await anyio.Event().wait()

    world.host.on_callback = stall
    # When
    response = await world.post(world.interaction([world.attachment("report.docx")]))
    # Then: the webhook answered when the window closed, and the unanswered deferral is left to reconcile
    assert (response.status_code, response.content) == (202, b"")
    assert world.host.callback_count() == 1
    row = await world.intake()
    assert (row["phase"], row["claimed"], row["due"]) == ("recorded", False, True)
