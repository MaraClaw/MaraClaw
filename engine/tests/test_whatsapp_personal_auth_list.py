import json
import sys
from collections.abc import Mapping
from uuid import uuid4

import anyio
import pytest
from anyio.abc import Process
from fastapi import HTTPException
from pydantic import ValidationError
from tests.test_whatsapp_personal_diagnostics import connection

from app.core.json_types import JsonValue
from app.services.channels import whatsapp_personal_events as events
from app.services.channels.whatsapp_personal_child import PersonalChild
from app.services.channels.whatsapp_personal_media_reader import AuthStoreFailedError, IntakeQueues, read_frames
from app.services.channels.whatsapp_personal_media_transport import MediaTransport
from app.services.channels.whatsapp_personal_protocol import (
    AUTH_LIST_ID_MAX_BYTES,
    AUTH_LIST_PAGE_LIMIT,
    AuthListIds,
    Message,
    child_frame,
)

__all__ = ["connection"]

FRAME_CAP = 1048576
LIST = {
    "type": "auth_list_ids",
    "id": "list",
    "token": "capability",
    "category": "message-secret",
    "after": None,
    "limit": AUTH_LIST_PAGE_LIMIT,
}


def without(frame: Mapping[str, object], field: str) -> dict[str, object]:
    return {key: value for key, value in frame.items() if key != field}


@pytest.mark.parametrize(
    ("frame", "accepted"),
    [
        (LIST, True),
        ({**LIST, "after": "10000000002@s.whatsapp.net_10000000001@s.whatsapp.net_ABC"}, True),
        ({**LIST, "after": "x" * AUTH_LIST_ID_MAX_BYTES}, True),
        ({**LIST, "limit": 1}, True),
        ({**LIST, "limit": 0}, False),
        ({**LIST, "limit": AUTH_LIST_PAGE_LIMIT + 1}, False),
        ({**LIST, "limit": True}, False),
        ({**LIST, "limit": "64"}, False),
        ({**LIST, "after": "x" * (AUTH_LIST_ID_MAX_BYTES + 1)}, False),
        ({**LIST, "after": 5}, False),
        ({**LIST, "category": ""}, False),
        ({**LIST, "category": "c" * 257}, False),
        ({**LIST, "ids": ["private"]}, False),
        (without(LIST, "after"), False),
        (without(LIST, "limit"), False),
    ],
)
def test_page_request_frame_is_strict(frame, accepted):
    if accepted:
        assert isinstance(child_frame.validate_json(json.dumps(frame)), AuthListIds)
    else:
        with pytest.raises(ValidationError):
            _ = child_frame.validate_json(json.dumps(frame))


async def test_handle_frame_answers_a_page_request_from_the_dao(connection, monkeypatch):
    calls = []

    async def page(owner, category, after, limit):
        calls.append((owner, category, after, limit))
        return ["10000000002@s.whatsapp.net_10000000001@s.whatsapp.net_ABC", "a_b_c"]

    monkeypatch.setattr(events, "list_auth_ids", page)
    frame = AuthListIds.model_validate({**LIST, "after": "cursor"})
    assert await events.handle_frame(connection, frame) == [
        "10000000002@s.whatsapp.net_10000000001@s.whatsapp.net_ABC",
        "a_b_c",
    ]
    assert calls == [(connection, "message-secret", "cursor", AUTH_LIST_PAGE_LIMIT)]


class RecordingPeer:
    def __init__(self, connection, process):
        self.connection = connection
        self.run_id = uuid4()
        self.token = "capability"
        self.process: Process | None = process
        self.written = []
        self.media = MediaTransport(self.write, self.token)

    async def write(self, value):
        self.written.append(value)

    def observe_link(self, *, up):
        pass


async def read_one(connection, frame):
    script = f"import sys; sys.stdout.write({json.dumps(json.dumps(frame))} + chr(10)); sys.stdout.flush()"
    process = await anyio.open_process([sys.executable, "-I", "-c", script])
    peer = RecordingPeer(connection, process)
    text_send, text_receive = anyio.create_memory_object_stream[Message](1)
    media_send, media_receive = anyio.create_memory_object_stream[Message](1)
    drained = anyio.Event()
    drained.set()
    try:
        async with text_send, text_receive, media_send, media_receive:
            with anyio.fail_after(10):
                _ = await read_frames(peer, IntakeQueues(text=text_send, media=media_send, text_drained=drained))
    finally:
        _ = await process.wait()
        await process.aclose()
    return peer.written


async def test_the_frame_reader_returns_a_page_in_a_result_frame(connection, monkeypatch):
    async def page(owner, category, after, limit):
        return ["a", "b"]

    monkeypatch.setattr(events, "list_auth_ids", page)
    written = await read_one(connection, LIST)
    assert written == [
        {"type": "result", "id": "list", "token": "capability", "ok": True, "value": ["a", "b"], "error": None}
    ]


async def test_the_frame_reader_fails_closed_when_a_page_cannot_be_read(connection, monkeypatch):
    async def page(owner, category, after, limit):
        raise HTTPException(409, "auth_store_failed")

    monkeypatch.setattr(events, "list_auth_ids", page)
    with pytest.raises(AuthStoreFailedError):
        _ = await read_one(connection, LIST)


async def test_worst_case_page_stays_far_below_the_frame_cap_through_the_real_writer(connection):
    # Control characters expand six-fold in JSON, the worst case for a byte of key id.
    ids: list[JsonValue] = [
        f"{index:03d}".ljust(AUTH_LIST_ID_MAX_BYTES, "\x01") for index in range(AUTH_LIST_PAGE_LIMIT)
    ]
    reader = "import sys; print(len(sys.stdin.buffer.readline()))"
    process = await anyio.open_process([sys.executable, "-I", "-c", reader])
    child = PersonalChild(connection)
    child.process = process
    try:
        with anyio.fail_after(10):
            await child.write(
                {"type": "result", "id": "i" * 256, "token": "t" * 512, "ok": True, "value": ids, "error": None}
            )
            assert process.stdout is not None
            size = int(await process.stdout.receive())
    finally:
        _ = await process.wait()
        await process.aclose()
    assert size * 4 <= FRAME_CAP
