import asyncio
import json
import threading
from concurrent.futures import CancelledError
from uuid import uuid4

import pytest
from tests.dingtalk_intake_fakes import MemoryDingTalkIntakes

from app.core.domain.channels import ChannelType
from app.runtime.callbacks import CallbackAdmission, CallbackRefusedError
from app.services.channels import dingtalk_intake, dingtalk_media, submissions
from app.services.channels.dingtalk_message import media_event
from app.services.channels.stream_source import StreamSource


async def test_sdk_submissions_are_bounded_before_launch_and_closed_submissions_never_start():
    owner = CallbackAdmission()
    entered = []

    async def work():
        entered.append(True)

    def burst():
        accepted, refused = [], []
        for _ in range(32):
            try:
                accepted.append(owner.submit(asyncio_loop, work))
            except CallbackRefusedError as error:
                refused.append(error)
        owner.close()
        return accepted, refused

    asyncio_loop = asyncio.get_running_loop()
    # Run without yielding the application loop so all admitted work is still pending.
    replies = []
    thread = threading.Thread(target=lambda: replies.append(burst()))
    thread.start()
    thread.join(1)
    assert not thread.is_alive()
    await owner.stop()
    accepted, refused = replies[0]
    assert len(accepted) == 8
    assert len(refused) == 24
    assert entered == []
    for future in accepted:
        with pytest.raises(CallbackRefusedError):
            future.result()


async def test_cancelled_sdk_submission_retains_capacity_until_application_cleanup_finishes():
    owner = CallbackAdmission()
    started, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def work():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelling.set()
            await release.wait()

    futures = [owner.submit(asyncio.get_running_loop(), work) for _ in range(8)]
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert futures[0].cancel()
        await asyncio.wait_for(cancelling.wait(), 1)
        with pytest.raises(CallbackRefusedError, match="full"):
            owner.submit(asyncio.get_running_loop(), work)
        release.set()
        await owner.stop()
        assert not owner.tasks
        for future in futures:
            with pytest.raises(CancelledError):
                future.result()
    finally:
        release.set()
        await owner.stop()


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_application_callback_releases_capacity_after_every_outcome(outcome):
    owner = CallbackAdmission()
    entered = asyncio.Event()

    async def first():
        entered.set()
        if outcome == "failure":
            raise ValueError("enrichment failed")
        if outcome == "cancel":
            await asyncio.Event().wait()

    first_task = asyncio.create_task(owner.run(first))
    await entered.wait()
    if outcome == "cancel":
        first_task.cancel()
    await asyncio.gather(first_task, return_exceptions=True)
    started, release = [], asyncio.Event()

    async def next_callback():
        started.append(True)
        await release.wait()

    admitted = [asyncio.create_task(owner.run(next_callback)) for _ in range(8)]
    try:
        await asyncio.sleep(0)
        assert len(started) == 8
    finally:
        release.set()
        await asyncio.gather(*admitted)
        await owner.stop()


async def test_dingtalk_media_admissions_share_the_bound_and_record_without_downloading(monkeypatch):
    # Given: eight media admissions held in the intake record, and every download path armed to fail
    owner = CallbackAdmission()
    intakes, release, full = MemoryDingTalkIntakes(), asyncio.Event(), asyncio.Event()
    source = StreamSource(uuid4(), uuid4(), ChannelType.DINGTALK, "websocket", "app", "digest")
    recording = []
    record = intakes.record

    async def record_when_released(intake):
        recording.append(intake.event_key)
        if len(recording) == 8:
            full.set()
        await release.wait()
        return await record(intake)

    async def not_a_replay(_event):
        return False

    async def download(*_args, **_kwargs):
        raise AssertionError("an SDK callback must not download")

    monkeypatch.setattr(intakes, "record", record_when_released)
    monkeypatch.setattr(dingtalk_intake, "dingtalk_intake_dao", intakes)
    monkeypatch.setattr(submissions, "hold_channel_event", not_a_replay)
    monkeypatch.setattr(dingtalk_media, "download_dingtalk_media", download)

    def admission(index: int):
        event, descriptor = media_event(
            {"msgtype": "file", "content": {"downloadCode": f"code-{index}", "fileName": "report.docx"}},
            source=source,
            agent_id=source.agent_id,
            sender_staff_id="staff",
            conversation_id="chat",
            conversation_type="1",
            message_id=f"message-{index}",
        )
        return lambda: dingtalk_intake.admit_dingtalk_media(event, descriptor)

    loop = asyncio.get_running_loop()
    admitted = [owner.submit(loop, admission(index)) for index in range(8)]
    try:
        await asyncio.wait_for(full.wait(), 1)
        # When: a ninth arrives while the eight wait on the database
        with pytest.raises(CallbackRefusedError, match="full"):
            owner.submit(loop, admission(8))
        release.set()
        await asyncio.wait_for(asyncio.gather(*(asyncio.wrap_future(future) for future in admitted)), 1)
        # Then: exactly the admitted eight were recorded, the capacity is free again, and nothing was downloaded
        keys = [json.dumps(["app", "chat", f"message-{index}"], separators=(",", ":")) for index in range(8)]
        assert sorted(row.intake.event_key for row in intakes.rows) == sorted(keys)
        assert not owner.tasks
        assert await asyncio.wait_for(asyncio.wrap_future(owner.submit(loop, admission(9))), 1) is None
        assert len(intakes.rows) == 9
    finally:
        release.set()
        await owner.stop()
