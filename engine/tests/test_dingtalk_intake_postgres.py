import base64
import json

import anyio
import httpx
import pytest
from tests.channel_media_fixtures import GatedStream
from tests.channel_submission_fixtures import channel_db, receipt_db
from tests.dingtalk_intake_fixtures import APP_KEY, LAPSE, SECRET, Crash, DingTalkWorld, accepted_file, dingtalk_world

__all__ = ["channel_db", "dingtalk_world", "receipt_db"]

from app.api import dingtalk
from app.db.session import transaction
from app.services.channels import dingtalk_intake, submissions


def dies() -> httpx.Response:
    raise Crash


async def test_admission_commits_the_intake_before_any_file_is_fetched_and_keeps_no_secret(
    dingtalk_world: DingTalkWorld,
):
    # Given / When: a file message passes the callback's admission
    world = dingtalk_world
    await world.admit(await world.file())
    # Then: the work is durable for another session, with nothing fetched, claimed or accepted
    row = await world.intake()
    assert (row["phase"], row["attempts"], row["confirmed"], row["event_kept"], row["claimed"]) == (
        "pending",
        0,
        0,
        True,
        False,
    )
    assert world.host.requests == []
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}
    # And: the row names the DingTalk app and holds no credential
    rows = await world.committed(
        "SELECT account_id, event::text AS event, media::text AS media, coalesce(reason, '') AS reason "
        "FROM dingtalk_media_intakes"
    )
    assert rows[0]["account_id"] == APP_KEY
    assert SECRET not in json.dumps(rows)


async def test_a_crash_after_capture_is_finished_by_the_next_worker_with_one_turn(dingtalk_world: DingTalkWorld):
    # Given: a captured file message whose first owner dies in the middle of the download
    world = dingtalk_world
    await world.admit(await world.file())
    world.host.files["code-1"] = dies
    with pytest.raises(Crash):
        await dingtalk_intake.run_pass()
    row = await world.intake()
    assert (row["phase"], row["attempts"], row["confirmed"], row["claimed"]) == ("pending", 1, 0, True)
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}
    # When: its lease lapses and a replacement worker runs, with no help from DingTalk
    await world.change(LAPSE)
    del world.host.files["code-1"]
    await dingtalk_intake.run_pass()
    # Then: one turn holds the file, and the intake kept nothing it no longer needs
    row = await world.intake()
    assert (row["phase"], row["reason"], row["event_kept"], row["claimed"]) == ("accepted", "accepted", False, False)
    (stored,) = await world.uploads()
    assert await world.transcript() == accepted_file(stored, "report.docx")
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}


async def test_a_crash_after_a_file_was_confirmed_resumes_with_the_stored_file_in_provider_order(
    dingtalk_world: DingTalkWorld,
):
    # Given: a rich text message with two images whose owner dies in the second download, after the first was confirmed
    world = dingtalk_world
    content = {"richText": [{"text": "look"}, {"downloadCode": "img-1"}, {"downloadCode": "img-2"}]}
    await world.admit(await world.delivery("richText", "native-2", content, text="look", media=("img-1", "img-2")))
    world.host.files["img-1"] = lambda: httpx.Response(200, content=b"first image")
    world.host.files["img-2"] = dies
    with pytest.raises(Crash):
        await dingtalk_intake.run_pass()
    assert (await world.intake())["confirmed"] == 1
    # When: the lease lapses and a replacement owner runs
    await world.change(LAPSE)
    world.host.files["img-2"] = lambda: httpx.Response(200, content=b"second image")
    await dingtalk_intake.run_pass()
    # Then: the first image was fetched once, and one turn carries both in provider order
    assert world.host.downloads() == ["img-1", "img-2", "img-2"]
    (saved,) = await world.transcript()
    paths = [line.removeprefix("[file:").removesuffix("]") for line in saved.splitlines()[:2]]
    assert [await world.storage.read_bytes(f"{world.agent_id}/{path}") for path in paths] == [
        b"first image",
        b"second image",
    ]
    assert saved.splitlines()[2:] == ["look"]
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}
    # And: the model's input holds both images, the resumed one read back from its stored file
    (sent,) = await world.committed("SELECT content FROM gateway_messages")
    for body in (b"first image", b"second image"):
        assert f"[image_data:data:image/jpeg;base64,{base64.b64encode(body).decode()}]" in str(sent["content"])


async def test_a_crash_inside_acceptance_rolls_back_and_the_next_owner_reuses_the_stored_file(
    dingtalk_world: DingTalkWorld, monkeypatch
):
    # Given: a worker that dies after the chat accepted the turn, before the intake settled
    world = dingtalk_world
    await world.admit(await world.file())
    original = dingtalk.accept_channel_event

    async def accept_then_crash(*args, **kwargs):
        _ = await original(*args, **kwargs)
        raise Crash

    monkeypatch.setattr(dingtalk, "accept_channel_event", accept_then_crash)
    with pytest.raises(Crash):
        await dingtalk_intake.run_pass()
    # Then: no part of the turn committed, and the confirmed file waits for the next owner
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 1}
    row = await world.intake()
    assert (row["phase"], row["confirmed"]) == ("pending", 1)
    # When: the claim lapses and a healthy worker runs
    monkeypatch.setattr(dingtalk, "accept_channel_event", original)
    await world.change(LAPSE)
    await dingtalk_intake.run_pass()
    # Then: one turn with the file stored by the first attempt, fetched once
    (stored,) = await world.uploads()
    assert await world.transcript() == accepted_file(stored, "report.docx")
    assert world.host.downloads() == ["code-1"]
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}


async def test_a_replacement_owner_finishes_abandoned_work_and_the_late_owner_cannot_confirm_or_accept(
    dingtalk_world: DingTalkWorld,
):
    # Given: a first owner stuck in the download
    world = dingtalk_world
    gate = GatedStream()
    world.host.files["code-1"] = lambda: httpx.Response(200, stream=gate)
    await world.admit(await world.file())
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(dingtalk_intake.run_pass)
            await gate.started.wait()
            # Then: no database connection is held while the download waits
            assert world.pool.in_use == 0
            # When: its lease lapses, a replacement owner completes the message, and the first owner then finishes
            await world.change(LAPSE)
            del world.host.files["code-1"]
            await dingtalk_intake.run_pass()
            gate.release.set()
    # Then: the replacement's turn stands alone; the late owner neither confirmed nor accepted anything
    row = await world.intake()
    assert (row["phase"], row["reason"], row["confirmed"]) == ("accepted", "accepted", 0)
    assert len(await world.transcript()) == 1
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}


async def test_duplicate_deliveries_add_one_intake_and_one_turn_and_a_conflicting_one_is_refused(
    dingtalk_world: DingTalkWorld,
):
    # Given: a captured message, delivered again while it is open, and a different message under the same ID
    world = dingtalk_world
    delivery = await world.file()
    await world.admit(delivery)
    await world.admit(delivery)
    assert (await world.counts())["intakes"] == 1
    other = await world.file(name="other.docx", code="code-9")
    with pytest.raises(submissions.ChannelEventConflictError):
        await world.admit(other)
    # When: a worker finishes it, and both deliveries come again
    await dingtalk_intake.run_pass()
    await world.admit(delivery)
    with pytest.raises(submissions.ChannelEventConflictError):
        await world.admit(other)
    # Then: one intake, one receipt, one turn, and one download
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}
    assert world.host.downloads() == ["code-1"]


async def test_a_receipt_committed_without_the_intake_settling_is_reconciled_not_repeated(
    dingtalk_world: DingTalkWorld,
):
    # Given: a captured message whose turn the chat already accepted while its intake stayed open
    world = dingtalk_world
    delivery = await world.file()
    await world.admit(delivery)
    async with transaction(world.fixture.db.first):
        _ = await submissions.accept_channel_event(delivery.event)
    # When
    await dingtalk_intake.run_pass()
    # Then: the receipt settles the intake; nothing is fetched, stored or accepted again
    row = await world.intake()
    assert (row["phase"], row["reason"]) == ("accepted", "receipt_reconciled")
    assert world.host.requests == []
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}


async def test_the_same_message_replayed_during_recovery_adds_no_work(dingtalk_world: DingTalkWorld):
    # Given: a worker holding the message in the middle of its download
    world = dingtalk_world
    gate = GatedStream()
    world.host.files["code-1"] = lambda: httpx.Response(200, stream=gate)
    delivery = await world.file()
    await world.admit(delivery)
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(dingtalk_intake.run_pass)
            await gate.started.wait()
            # When: DingTalk delivers it again
            await world.admit(delivery)
            gate.release.set()
    # Then: one intake and one accepted turn, and a replay after acceptance is answered from the receipt alone
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}
    await world.admit(delivery)
    assert await world.counts() == {"receipts": 1, "messages": 1, "intakes": 1}
    assert world.host.downloads() == ["code-1"]


async def test_a_draining_worker_takes_no_work_and_leaves_the_intake_for_the_next_one(dingtalk_world: DingTalkWorld):
    # Given: a captured message and a worker that is draining
    world = dingtalk_world
    await world.admit(await world.file())
    # When
    await dingtalk_intake.run_pass(lambda: True)
    # Then: nothing was claimed or fetched
    row = await world.intake()
    assert (row["phase"], row["attempts"], row["claimed"]) == ("pending", 0, False)
    assert world.host.requests == []
    # And: the next worker finishes it
    await dingtalk_intake.run_pass()
    assert (await world.intake())["phase"] == "accepted"


async def test_deleting_the_channel_retires_its_intake_even_mid_download(dingtalk_world: DingTalkWorld):
    # Given: a worker in the middle of a message's download
    world = dingtalk_world
    gate = GatedStream()
    world.host.files["code-1"] = lambda: httpx.Response(200, stream=gate)
    await world.admit(await world.file())
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(dingtalk_intake.run_pass)
            await gate.started.wait()
            # When: the channel is removed
            await world.change("DELETE FROM channel_configs WHERE id = %(id)s", {"id": world.config_id})
            gate.release.set()
    # Then: the intake went with it and nothing was accepted
    assert await world.counts() == {"receipts": 0, "messages": 0, "intakes": 0}
    await dingtalk_intake.run_pass()
    assert world.host.downloads() == ["code-1"]
