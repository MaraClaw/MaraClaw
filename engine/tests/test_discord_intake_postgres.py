from unittest.mock import AsyncMock

import anyio
import httpx
import pytest
from tests.channel_media_fixtures import GatedStream, set_attachment_limit
from tests.channel_submission_fixtures import channel_db, receipt_db
from tests.discord_intake_fixtures import LAPSE, Crash, DiscordWorld, accepted, discord_world

__all__ = ["channel_db", "discord_world", "receipt_db"]

from app.dao.discord_intake_dao import discord_intake_dao
from app.db.session import transaction
from app.services.channels import discord_intake, submissions
from app.services.channels.media_limits import skipped_attachments_note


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
