import json
import sys
from collections.abc import Mapping
from typing import override
from unittest.mock import AsyncMock
from uuid import uuid4

import anyio
import pytest
from anyio.abc import Process
from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from psycopg_pool import PoolTimeout, TooManyRequests
from pydantic import ValidationError
from tests.test_whatsapp_personal_diagnostics import connection

from app.core.json_types import JsonValue
from app.db.errors import DbError, LockWaitTimeoutError, PoolCheckoutTimeoutError, QueryCanceledError
from app.services.channels import whatsapp_personal_events as events
from app.services.channels.whatsapp_personal_child import PersonalChild
from app.services.channels.whatsapp_personal_media_reader import AuthStoreFailedError, IntakeQueues, read_frames
from app.services.channels.whatsapp_personal_media_transport import MediaTransport
from app.services.channels.whatsapp_personal_protocol import (
    AUTH_LIST_ID_MAX_BYTES,
    AUTH_LIST_PAGE_LIMIT,
    AuthListIds,
    Closed,
    Message,
    child_frame,
)
from app.services.channels.whatsapp_personal_read_outage import AuthReadUnavailableError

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
        self.outage: AuthReadUnavailableError | None = None
        self.written = []
        self.media = MediaTransport(self.write, self.token)

    async def write(self, value):
        self.written.append(value)

    def observe_link(self, *, up):
        pass


async def read_one(connection, frame, peer=None):
    # One write, so several frames reach the reader together, as they do when a child queues them behind each other.
    payload = "".join(json.dumps(each) + "\n" for each in ([frame] if isinstance(frame, Mapping) else frame))
    script = f"import sys; sys.stdout.write({json.dumps(payload)}); sys.stdout.flush()"
    process = await anyio.open_process([sys.executable, "-I", "-c", script])
    peer = RecordingPeer(connection, process) if peer is None else peer
    peer.process = process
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


CLOSED = {"type": "closed", "id": "closed", "token": "capability", "reason": "auth_read_unavailable"}
OUTAGE_CLOSE = {**CLOSED, "operation": "auth_get", "request_id": "read-1"}
GET = {"type": "auth_get", "id": "get", "token": "capability", "category": "session", "ids": ["canary-key-id"]}
SET = {
    "type": "auth_set",
    "id": "set",
    "token": "capability",
    "batches": [{"category": "lid-mapping", "values": {"a": "1@lid"}}],
}
CREDS = {"type": "creds_set", "id": "creds", "token": "capability", "creds": "{}"}


@pytest.mark.parametrize(
    ("frame", "accepted"),
    [
        (OUTAGE_CLOSE, True),
        ({**OUTAGE_CLOSE, "operation": "auth_list_ids"}, True),
        ({**CLOSED, "reason": "shutdown"}, True),
        ({**CLOSED, "reason": "auth_store_failed"}, True),
        ({**OUTAGE_CLOSE, "reason": "auth_store_failed", "operation": "creds_set"}, True),
        (CLOSED, False),
        ({**OUTAGE_CLOSE, "operation": "auth_set"}, False),
        ({**OUTAGE_CLOSE, "operation": "creds_set"}, False),
        (without(OUTAGE_CLOSE, "request_id"), False),
        (without(OUTAGE_CLOSE, "operation"), False),
        ({**OUTAGE_CLOSE, "reason": "logged_out"}, False),
        ({**OUTAGE_CLOSE, "operation": "auth_peek"}, False),
        ({**OUTAGE_CLOSE, "request_id": ""}, False),
        ({**OUTAGE_CLOSE, "request_id": "r" * 257}, False),
        ({**OUTAGE_CLOSE, "extra": 1}, False),
    ],
    ids=[
        "outage_of_a_lookup",
        "outage_of_an_enumeration",
        "plain_shutdown",
        "plain_store_failure",
        "store_failure_of_a_write",
        "outage_names_no_request",
        "outage_of_a_write",
        "outage_of_a_credentials_write",
        "outage_without_a_request_id",
        "outage_without_an_operation",
        "revocation_names_a_request",
        "unknown_operation",
        "empty_request_id",
        "oversized_request_id",
        "extra_field",
    ],
)
def test_closed_frame_failure_information_is_strict(frame, accepted):
    if accepted:
        assert isinstance(child_frame.validate_json(json.dumps(frame)), Closed)
    else:
        with pytest.raises(ValidationError):
            _ = child_frame.validate_json(json.dumps(frame))


def raising(error):
    async def fail(*_args):
        raise error

    return fail


def refusal(frame, code):
    return {"type": "result", "id": frame["id"], "token": "capability", "ok": False, "value": None, "error": code}


@pytest.mark.parametrize(
    "error",
    [
        PoolTimeout("pool busy"),
        TooManyRequests("queue full"),
        PoolCheckoutTimeoutError(),
        QueryCanceledError(),
        LockWaitTimeoutError(),
    ],
    ids=["pool_timeout", "queue_full", "checkout_timeout", "statement_canceled", "lock_timeout"],
)
@pytest.mark.parametrize(
    ("patched", "frame", "operation"),
    [("read_auth", GET, "auth_get"), ("list_auth_ids", LIST, "auth_list_ids")],
    ids=["lookup", "enumeration"],
)
async def test_a_temporary_read_failure_is_reported_as_unavailable_not_as_a_store_failure(
    connection, monkeypatch, patched, frame, operation, error
):
    monkeypatch.setattr(events, patched, raising(error))
    peer = RecordingPeer(connection, None)
    with pytest.raises(AuthReadUnavailableError) as raised:
        _ = await read_one(connection, frame, peer)
    assert raised.value.operation == operation
    assert raised.value.__cause__ is error
    assert peer.written == [refusal(frame, "auth_read_unavailable")]


@pytest.mark.parametrize(
    ("patched", "frame", "error"),
    [
        ("read_auth", GET, InvalidTag()),
        ("read_auth", GET, DbError("connection lost")),
        ("list_auth_ids", LIST, DbError("connection lost")),
        ("write_auth_batch", SET, QueryCanceledError()),
        ("write_auth", CREDS, PoolCheckoutTimeoutError()),
    ],
    ids=["corrupt_ciphertext", "lookup_lost", "enumeration_lost", "write_canceled", "creds_busy"],
)
async def test_nothing_but_a_temporary_read_failure_is_ever_reported_as_unavailable(
    connection, monkeypatch, patched, frame, error
):
    monkeypatch.setattr(events, patched, raising(error))
    peer = RecordingPeer(connection, None)
    with pytest.raises(type(error)) as raised:
        _ = await read_one(connection, frame, peer)
    assert raised.value is error
    assert not isinstance(raised.value, AuthReadUnavailableError)
    assert peer.written == []


async def test_a_fence_failure_on_a_lookup_stays_a_store_failure(connection, monkeypatch):
    monkeypatch.setattr(events, "read_auth", raising(HTTPException(409, "auth_store_failed")))
    peer = RecordingPeer(connection, None)
    with pytest.raises(AuthStoreFailedError):
        _ = await read_one(connection, GET, peer)
    assert peer.written == [refusal(GET, "auth_store_failed")]


class GonePeer(RecordingPeer):
    @override
    async def write(self, value):
        raise anyio.BrokenResourceError


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (PoolTimeout("pool busy"), AuthReadUnavailableError),
        (HTTPException(409, "auth_store_failed"), AuthStoreFailedError),
    ],
    ids=["outage", "fence_failure"],
)
async def test_a_failure_the_peer_can_no_longer_hear_still_raises_its_typed_failure(
    connection, monkeypatch, error, expected
):
    monkeypatch.setattr(events, "read_auth", raising(error))
    with pytest.raises(expected):
        _ = await read_one(connection, GET, GonePeer(connection, None))


@pytest.mark.parametrize(
    ("patched", "frame"), [("write_auth_batch", SET), ("write_auth", CREDS)], ids=["key_batch", "credentials"]
)
async def test_a_write_racing_shutdown_fails_closed_as_a_store_failure(connection, monkeypatch, patched, frame):
    # Given a write whose fence was lost because the claim was revoked as the bridge shut down.
    monkeypatch.setattr(events, patched, raising(HTTPException(409, "auth_store_failed")))
    peer = RecordingPeer(connection, None)
    # When the reader handles it.
    with pytest.raises(AuthStoreFailedError):
        _ = await read_one(connection, frame, peer)
    # Then the bridge is told it was a store failure, never an outage a retry could revive.
    assert peer.written == [refusal(frame, "auth_store_failed")]


def returning(value):
    async def serve(*_args):
        return value

    return serve


@pytest.mark.parametrize(
    ("frame", "patched", "stand_in"),
    [
        (SET, "write_auth_batch", raising(PoolTimeout("pool busy"))),
        (CREDS, "write_auth", raising(TooManyRequests("queue full"))),
        ({**CREDS, "creds": "not json"}, "write_auth", raising(AssertionError("validated before it is written"))),
        (GET, "read_auth", returning({"canary-key-id": "not json"})),
    ],
    ids=["write_pool_timeout", "write_queue_full", "malformed_credentials_write", "malformed_stored_value_read"],
)
async def test_a_raw_driver_error_or_a_malformed_value_on_an_auth_request_is_a_store_failure(
    connection, monkeypatch, frame, patched, stand_in
):
    # Given an auth request that fails on a raw driver error, or on a value the store should never hold.
    monkeypatch.setattr(events, patched, stand_in)
    peer = RecordingPeer(connection, None)
    # When the reader handles it.
    with pytest.raises(AuthStoreFailedError):
        _ = await read_one(connection, frame, peer)
    # Then it is refused as a store failure, which ends the run terminally: never an outage, never a transport retry.
    assert peer.written == [refusal(frame, "auth_store_failed")]


@pytest.mark.parametrize(
    ("sent", "close", "retried"),
    [
        ([GET], {**OUTAGE_CLOSE, "request_id": "get"}, True),
        ([LIST], {**OUTAGE_CLOSE, "operation": "auth_list_ids", "request_id": "list"}, True),
        ([], OUTAGE_CLOSE, False),
        ([GET], {**OUTAGE_CLOSE, "operation": "auth_list_ids", "request_id": "get"}, False),
        ([SET], {**OUTAGE_CLOSE, "request_id": "set"}, False),
        ([CREDS], {**OUTAGE_CLOSE, "request_id": "creds"}, False),
    ],
    ids=["lookup", "enumeration", "unknown_request", "wrong_operation", "write_as_read", "credentials_write_as_read"],
)
async def test_an_outage_close_keeps_its_category_only_for_a_read_this_child_made(
    connection, monkeypatch, sent, close, retried
):
    # Given a bridge whose requests all succeed and a close that names one of them as a failed read.
    interrupted, revoked = AsyncMock(return_value=True), AsyncMock()
    for patched, value in [("read_auth", {}), ("list_auth_ids", []), ("write_auth_batch", None), ("write_auth", None)]:
        monkeypatch.setattr(events, patched, returning(value))
    monkeypatch.setattr(events, "interrupted", interrupted)
    monkeypatch.setattr(events, "revoke_current_claim", revoked)
    # When the reader handles the requests and then the close.
    _ = await read_one(connection, [*sent, close])
    # Then only a read the child really sent keeps the outage category; any other close is a store failure.
    if retried:
        interrupted.assert_awaited_once_with(connection)
        revoked.assert_not_awaited()
    else:
        interrupted.assert_not_awaited()
        revoked.assert_awaited_once_with(connection, "auth_store_failed")


@pytest.mark.parametrize(
    ("frame", "patched"), [(SET, "write_auth_batch"), (CREDS, "write_auth")], ids=["key_batch", "credentials"]
)
async def test_a_write_queued_behind_a_failed_read_never_starts_and_is_no_isolated_outage(
    connection, monkeypatch, frame, patched
):
    # Given a lookup that fails on a busy pool with a write already queued behind it.
    write = AsyncMock()
    monkeypatch.setattr(events, "read_auth", raising(PoolTimeout("pool busy")))
    monkeypatch.setattr(events, patched, write)
    peer = RecordingPeer(connection, None)
    # When the reader handles both.
    with pytest.raises(AuthStoreFailedError) as raised:
        _ = await read_one(connection, [GET, frame], peer)
    # Then the write is refused without touching the store and the run ends as a store failure.
    write.assert_not_awaited()
    assert peer.written == [refusal(GET, "auth_read_unavailable"), refusal(frame, "auth_store_failed")]
    assert isinstance(raised.value.__cause__, AuthReadUnavailableError)


@pytest.mark.parametrize(
    ("error", "outage"),
    [
        (PoolCheckoutTimeoutError(), True),
        (QueryCanceledError(), True),
        (LockWaitTimeoutError(), True),
        (DbError("connection lost"), False),
    ],
    ids=["checkout_timeout", "statement_canceled", "lock_timeout", "database_error"],
)
async def test_a_proven_read_close_whose_charge_fails_is_the_outage_only_on_a_temporary_overload(
    connection, monkeypatch, error, outage
):
    # Given a lookup that fails on a busy pool, answered by the bridge's own close, whose backoff charge fails too.
    monkeypatch.setattr(events, "read_auth", raising(PoolTimeout("pool busy")))
    monkeypatch.setattr(events, "interrupted", raising(error))
    peer = RecordingPeer(connection, None)
    # When the reader handles the close.
    with pytest.raises(AuthReadUnavailableError if outage else DbError) as raised:
        _ = await read_one(connection, [GET, {**OUTAGE_CLOSE, "request_id": "get"}], peer)
    # Then a temporary overload is the typed outage for the child to settle; anything else is raised as it always was.
    assert (raised.value.__cause__ if outage else raised.value) is error
    assert peer.outage is not None


@pytest.mark.parametrize(
    ("close", "handled"),
    [
        ({**OUTAGE_CLOSE, "request_id": "get"}, "interrupted"),
        (
            {**CLOSED, "reason": "auth_store_failed", "operation": "auth_set", "request_id": "set"},
            "revoke_current_claim",
        ),
    ],
    ids=["its_own_outage_close", "a_write_close"],
)
async def test_the_bridge_verdict_after_a_failed_read_is_handled_instead_of_the_parents_outage(
    connection, monkeypatch, close, handled
):
    # Given a lookup that fails on a busy pool, answered by the bridge's own close.
    spies = {"interrupted": AsyncMock(return_value=True), "revoke_current_claim": AsyncMock()}
    monkeypatch.setattr(events, "read_auth", raising(PoolTimeout("pool busy")))
    for name, spy in spies.items():
        monkeypatch.setattr(events, name, spy)
    # When the reader handles the failure and the close behind it.
    _ = await read_one(connection, [GET, close])
    # Then the close decides, through exactly one handler, and no outage is raised over it.
    spies[handled].assert_awaited_once()
    assert sum(spy.await_count for spy in spies.values()) == 1
