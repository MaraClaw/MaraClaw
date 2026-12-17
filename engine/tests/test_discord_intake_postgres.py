from unittest.mock import AsyncMock

import anyio
import httpx
import pytest
from tests.channel_media_fixtures import GatedStream, set_attachment_limit
from tests.channel_source_fixtures import Chunked, ExactStream, bounded_body_reads, slices
from tests.channel_submission_fixtures import channel_db, receipt_db
from tests.discord_intake_fixtures import DUE, LAPSE, Crash, DiscordWorld, accepted, discord_world

__all__ = ["bounded_body_reads", "channel_db", "discord_world", "receipt_db"]

from app.core.json_types import json_object_from
from app.dao.discord_intake_dao import MAX_ATTEMPTS, discord_intake_dao
from app.db.session import transaction
from app.services.channels import discord_intake, submissions
from app.services.channels.media_limits import (
    MediaBudget,
    deadline_note,
    skipped_attachments_note,
    too_large_note,
)


async def test_a_restart_right_after_the_deferral_finishes_the_command_once(discord_world: DiscordWorld, monkeypatch):
    # Given: Discord takes the deferral, then the engine dies before it notes the acknowledgement
    world = discord_world
    world.host.on_callback = world.snapshot_intakes
    monkeypatch.setattr(discord_intake_dao, "settle_callback", AsyncMock(side_effect=Crash))
    with pytest.raises(Crash):
        _ = await world.post(world.interaction([world.attachment("report.docx")]))
    # Then: the work was durable before Discord heard anything, and nothing was downloaded or accepted
    assert world.intakes_at_callback == [1]
    assert (await world.intake())["phase"] == "recorded"
    assert world.host.downloads() == []
    # When: the webhook's claim lapses and a replacement worker runs; Discord says the deferral already landed
    await world.change(LAPSE)
    world.host.callbacks.append(httpx.Response(400, json={"code": 40060}))
    await discord_intake.run_pass()
    # Then: the conversation holds one request with its file, and the intake kept nothing it no longer needs
    row = await world.intake()
    assert (row["phase"], row["reason"], row["token_kept"], row["event_kept"]) == ("accepted", "accepted", False, False)
    assert await world.transcript() == accepted("[file: workspace/uploads/report.docx]")
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}
    assert world.host.callback_count() == 2
    assert world.host.downloads() == [world.path(world.attachment("report.docx"))]


async def test_a_crash_inside_acceptance_rolls_back_and_the_next_owner_reuses_the_stored_file(
    discord_world: DiscordWorld, monkeypatch
):
    # Given: an acknowledged command whose worker dies after the chat accepted it, before the intake settled
    world = discord_world
    assert (await world.post(world.interaction([world.attachment("report.docx")]))).status_code == 202
    original = submissions.accept_channel_event

    async def accept_then_crash(*args, **kwargs):
        _ = await original(*args, **kwargs)
        raise Crash

    monkeypatch.setattr(submissions, "accept_channel_event", accept_then_crash)
    with pytest.raises(Crash):
        await discord_intake.run_pass()
    # Then: no part of the turn committed, and the confirmed file waits for the next owner
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}
    row = await world.intake()
    assert (row["phase"], row["confirmed"]) == ("deferred", 1)
    # When: the claim lapses and a healthy worker runs
    monkeypatch.setattr(submissions, "accept_channel_event", original)
    await world.change(LAPSE)
    await discord_intake.run_pass()
    # Then: one turn with the file stored by the first attempt, fetched once
    assert await world.transcript() == accepted("[file: workspace/uploads/report.docx]")
    assert world.host.downloads() == [world.path(world.attachment("report.docx"))]
    stored = await world.storage.list_dir(f"{world.agent_id}/workspace/uploads")
    assert [entry.name for entry in stored] == ["report.docx"]


async def test_a_receipt_committed_without_the_intake_settling_is_reconciled_not_repeated(
    discord_world: DiscordWorld,
):
    # Given: an acknowledged command whose turn the chat already accepted while its intake stayed open
    world = discord_world
    body = world.interaction([world.attachment("report.docx")])
    assert (await world.post(body)).status_code == 202
    async with transaction(world.fixture.db.first):
        _ = await submissions.accept_channel_event(world.event(body))
    # When
    await discord_intake.run_pass()
    # Then: the receipt settles the intake; nothing is fetched, stored or accepted again
    row = await world.intake()
    assert (row["phase"], row["reason"]) == ("accepted", "receipt_reconciled")
    assert world.host.downloads() == []
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}


async def test_the_same_interaction_replayed_during_recovery_adds_no_work(discord_world: DiscordWorld):
    # Given: a worker holding the command in the middle of its download
    world = discord_world
    attachment = world.attachment("report.docx")
    gate = GatedStream()
    world.host.files[world.path(attachment)] = lambda: httpx.Response(200, stream=gate)
    body = world.interaction([attachment])
    assert (await world.post(body)).status_code == 202
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(discord_intake.run_pass)
            await gate.started.wait()
            # Then: the download runs with no database connection checked out
            assert world.pool.in_use == 0
            # When: Discord's request arrives again
            replay = await world.post(body)
            assert (replay.status_code, replay.content) == (202, b"")
            gate.release.set()
    # Then: one deferral, one intake and one accepted request
    assert world.host.callback_count() == 1
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}
    # And a replay after acceptance is answered from the receipt alone
    assert (await world.post(body)).status_code == 202
    assert (world.host.callback_count(), len(world.host.downloads())) == (1, 1)


async def test_racing_deliveries_send_one_deferral(discord_world: DiscordWorld):
    # Given: the first delivery is waiting on Discord's answer to its deferral
    world = discord_world
    entered, release = anyio.Event(), anyio.Event()

    async def hold() -> None:
        entered.set()
        await release.wait()

    world.host.on_callback = hold
    body = world.interaction([world.attachment("report.docx")])
    answers: list[httpx.Response] = []

    async def deliver() -> None:
        answers.append(await world.post(body))

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(deliver)
            await entered.wait()
            # When: the duplicate lands meanwhile
            answers.append(await world.post(body))
            release.set()
    # Then: both are answered with the empty 202, and Discord saw one deferral for one intake
    assert [(answer.status_code, answer.content) for answer in answers] == [(202, b""), (202, b"")]
    assert world.host.callback_count() == 1
    assert (await world.intake())["phase"] == "deferred"


async def test_a_replacement_owner_finishes_abandoned_work_and_the_late_owner_cannot_settle(
    discord_world: DiscordWorld,
):
    # Given: a first owner stuck in the download
    world = discord_world
    attachment = world.attachment("report.docx")
    gate = GatedStream()
    world.host.files[world.path(attachment)] = lambda: httpx.Response(200, stream=gate)
    assert (await world.post(world.interaction([attachment]))).status_code == 202
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(discord_intake.run_pass)
            await gate.started.wait()
            # When: its lease lapses and a replacement owner completes the command
            await world.change(LAPSE)
            del world.host.files[world.path(attachment)]
            await discord_intake.run_pass()
            # And: the first owner then finishes its download
            gate.release.set()
    # Then: the replacement's turn stands alone; the late owner neither confirmed nor accepted anything
    row = await world.intake()
    assert (row["phase"], row["reason"], row["confirmed"]) == ("accepted", "accepted", 0)
    assert await world.transcript() == accepted("[file: workspace/uploads/report.docx]")
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}


async def test_deleting_the_channel_retires_its_intake_even_mid_download(discord_world: DiscordWorld):
    # Given: a worker in the middle of a command's download
    world = discord_world
    attachment = world.attachment("report.docx")
    gate = GatedStream()
    world.host.files[world.path(attachment)] = lambda: httpx.Response(200, stream=gate)
    assert (await world.post(world.interaction([attachment]))).status_code == 202
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(discord_intake.run_pass)
            await gate.started.wait()
            # When: the channel is removed
            await world.change("DELETE FROM channel_configs WHERE id = %(id)s", {"id": world.config_id})
            gate.release.set()
    # Then: the intake went with it and nothing was accepted
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 0}
    # And: a later pass finds no work
    await discord_intake.run_pass()
    assert len(world.host.downloads()) == 1


async def test_the_attachment_limit_applies_before_any_download_and_keeps_the_native_identity(
    discord_world: DiscordWorld, monkeypatch
):
    # Given: a limit of one and a command with two files
    world = discord_world
    set_attachment_limit(monkeypatch, 1)
    first, second = world.attachment("report0.docx", 11), world.attachment("report1.docx", 12)
    body = world.interaction([first, second])
    # When: Discord delivers it
    response = await world.post(body)
    # Then: the empty 202 follows the deferral before any download
    assert (response.status_code, response.content) == (202, b"")
    assert (world.host.callback_count(), world.host.downloads()) == (1, [])
    # When: a worker finishes it
    await discord_intake.run_pass()
    # Then: only the first file was fetched, the second is noted, and the receipt still names both originals
    assert world.host.downloads() == [world.path(first)]
    assert await world.transcript() == accepted("[file: workspace/uploads/report0.docx]", skipped_attachments_note(1))
    async with transaction(world.fixture.db.first):
        assert await submissions.is_channel_event_replay(world.event(body))


async def test_an_application_changed_during_the_download_is_never_accepted(discord_world: DiscordWorld):
    # Given: a worker in the middle of a command's download
    world = discord_world
    attachment = world.attachment("report.docx")
    gate = GatedStream()
    world.host.files[world.path(attachment)] = lambda: httpx.Response(200, stream=gate)
    assert (await world.post(world.interaction([attachment]))).status_code == 202
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(discord_intake.run_pass)
            await gate.started.wait()
            # When: the channel is moved to another Discord application before the download ends
            await world.change(
                "UPDATE channel_configs SET app_id = '760000000000000004' WHERE id = %(id)s", {"id": world.config_id}
            )
            gate.release.set()
    # Then: the command sent to the old application is not accepted
    row = await world.intake()
    assert (row["phase"], row["reason"]) == ("failed", "channel_changed")
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}


async def test_a_retry_resumes_after_the_confirmed_file_and_the_turn_is_accepted_once(
    discord_world: DiscordWorld, bounded_body_reads
):
    # Given: a command with two files, the second of which the CDN drops on the first attempt
    world = discord_world
    first, second = world.attachment("report0.docx", 11), world.attachment("report1.docx", 12)
    attempts: list[int] = []

    def drops_once() -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.ReadError("connection reset")
        return httpx.Response(200, stream=Chunked([b"second file"]))

    world.host.files[world.path(first)] = lambda: httpx.Response(200, stream=Chunked([b"first file"]))
    world.host.files[world.path(second)] = drops_once
    assert (await world.post(world.interaction([first, second]))).status_code == 202
    # When: the first pass stores the first file and loses the second
    await discord_intake.run_pass()
    # Then: only the first file's outcome is kept, and nothing was accepted
    row = await world.intake()
    assert (row["confirmed"], row["reason"]) == (1, "ReadError")
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}
    # When: the retry comes due and a worker resumes
    await world.change(DUE)
    await discord_intake.run_pass()
    # Then: the first file was neither fetched nor uploaded again, and one receipt carries both
    assert world.host.downloads() == [world.path(first), world.path(second), world.path(second)]
    uploads = await world.storage.list_dir(f"{world.agent_id}/workspace/uploads")
    assert sorted(entry.name for entry in uploads) == ["report0.docx", "report1.docx"]
    assert await world.transcript() == accepted(
        "[file: workspace/uploads/report0.docx]", "[file: workspace/uploads/report1.docx]"
    )
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}
    assert bounded_body_reads


async def test_the_final_attempt_charges_what_an_aborted_read_pulled_and_keeps_it_on_the_row(
    discord_world: DiscordWorld, monkeypatch
):
    # Given: an event budget of one MiB and three files: one stored, one the CDN keeps dropping after 600 KiB, and one of 500 KiB
    world = discord_world
    budget, pulled = 1024 * 1024, 600 * 1024
    monkeypatch.setattr(discord_intake, "MediaBudget", lambda **kwargs: MediaBudget(remaining=budget, **kwargs))
    kept, dropped, later = (
        world.attachment("kept.docx", 11),
        world.attachment("dropped.docx", 12),
        world.attachment("later.docx", 13),
    )
    reset = httpx.ReadError("connection reset")
    world.host.files[world.path(kept)] = lambda: httpx.Response(200, stream=Chunked([b"office"]))
    world.host.files[world.path(dropped)] = lambda: httpx.Response(
        200, stream=Chunked(slices(b"d" * pulled, 32 * 1024), fail=reset)
    )
    world.host.files[world.path(later)] = lambda: httpx.Response(200, stream=ExactStream(500 * 1024))
    assert (await world.post(world.interaction([kept, dropped, later]))).status_code == 202
    # When: every attempt but the last loses the second file and is retried, the first file staying confirmed
    for _ in range(MAX_ATTEMPTS - 1):
        await discord_intake.run_pass()
        await world.change(DUE)
    row = await world.intake()
    assert (row["confirmed"], row["attempts"]) == (1, MAX_ATTEMPTS - 1)
    # And: the last attempt leaves the dropped file out, and its acceptance dies before it settles
    original = submissions.accept_channel_event

    async def accept_then_crash(*args, **kwargs):
        _ = await original(*args, **kwargs)
        raise Crash

    monkeypatch.setattr(submissions, "accept_channel_event", accept_then_crash)
    with pytest.raises(Crash):
        await discord_intake.run_pass()
    # Then: the row keeps every outcome with what it cost the event, the dropped file's actual bytes included
    (kept_row,) = await world.committed("SELECT media FROM discord_interaction_intakes")
    media = kept_row["media"]
    assert isinstance(media, list)
    outcomes = [json_object_from(item) for item in media]
    assert [(item["ordinal"], item["outcome"], item["read"]) for item in outcomes[:2]] == [
        (0, "stored", 6),
        (1, "skipped", pulled),
    ]
    assert outcomes[1]["note"] == deadline_note("dropped.docx")
    # And: the later file met only what the event had left, instead of a budget the dropped read never touched
    left = budget - 6 - pulled
    assert (outcomes[2]["outcome"], outcomes[2]["note"]) == ("skipped", too_large_note("later.docx", left))
    read = outcomes[2]["read"]
    assert isinstance(read, int)
    assert read > left
    # And: the confirmed file was never fetched or stored again
    assert world.host.downloads().count(world.path(kept)) == 1
    uploads = await world.storage.list_dir(f"{world.agent_id}/workspace/uploads")
    assert [entry.name for entry in uploads] == ["kept.docx"]
