import asyncio
import base64
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from fastapi import HTTPException

from app.core.json_types import JsonObject
from app.core.outbound_policy import OutboundPolicyError
from app.services import wechat_channel, wechat_message_processor
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.channels import submissions, wechat_media
from app.services.channels.media_limits import skipped_attachments_note
from app.services.storage_runtime import facade
from channel_media_fixtures import set_attachment_limit
from wechat_poll_fixtures import wechat_poll


@pytest.fixture
def intake(monkeypatch, tmp_path):
    poll = wechat_poll(credential="bot-secret")
    monkeypatch.setattr(facade, "_storage_backend", None)
    monkeypatch.setattr(
        facade,
        "get_settings",
        lambda: SimpleNamespace(STORAGE_BACKEND="local", STORAGE_LOCAL_ROOT=str(tmp_path), AGENT_DATA_DIR="unused"),
    )
    replay, accept, context = AsyncMock(return_value=False), AsyncMock(), AsyncMock()
    monkeypatch.setattr(submissions, "is_channel_event_replay", replay)
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    monkeypatch.setattr(wechat_channel, "remember_wechat_context", context)
    wire = SimpleNamespace(requests=[], payload=b"", status=200, headers={})

    def respond(request):
        wire.requests.append(request)
        return httpx.Response(wire.status, content=wire.payload, headers=wire.headers)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        wechat_media, "public_http_client", lambda **_: original(transport=httpx.MockTransport(respond))
    )
    return poll, wire, replay, accept, context


@pytest.fixture
def seen_before(monkeypatch):
    stand_in = AsyncMock(return_value=False)
    monkeypatch.setattr(wechat_channel, "is_wechat_rejection_replay", stand_in)
    return stand_in


@pytest.fixture
def rejections(monkeypatch, seen_before):
    rejected = AsyncMock()
    monkeypatch.setattr(wechat_channel, "reject_wechat_message", rejected)
    return rejected


def message(kind=4, key_encoding="raw", count=1, caption="", url="", defect=""):
    key = b"0123456789abcdef"
    key_base64 = base64.b64encode(key.hex().encode() if key_encoding == "hex" else key).decode()
    cdn: JsonObject = {"encrypt_query_param": "signed+query/secret", "aes_key": key_base64}
    if url:
        cdn["full_url"] = url
    descriptor: JsonObject = {"media": cdn}
    field = {2: "image_item", 4: "file_item", 5: "video_item"}[kind]
    if kind == 4:
        descriptor["file_name"] = "../report.docx"
    if key_encoding == "image_override":
        descriptor["aeskey"] = key.hex()
        cdn["aes_key"] = "invalid-base64"
    if key_encoding == "plain":
        cdn.pop("aes_key")
    if defect == "no_cdn_reference":
        cdn.pop("encrypt_query_param")
    if defect == "media_not_an_object":
        descriptor["media"] = "garbage"
    if defect == "hex_key_too_short":
        descriptor["aeskey"] = "0a" * 8
    if defect == "hex_key_not_hex":
        descriptor["aeskey"] = "z" * 32
    if defect == "hex_key_not_string":
        descriptor["aeskey"] = 42
    if defect == "base64_key_not_string":
        cdn["aes_key"] = ["not", "a", "key"]
    if defect == "base64_key_malformed":
        cdn["aes_key"] = "invalid-base64"
    if defect == "base64_key_too_short":
        cdn["aes_key"] = base64.b64encode(key[:-1]).decode()
    if defect == "base64_key_too_long":
        cdn["aes_key"] = base64.b64encode(key + b"0").decode()
    items = [{"type": kind, field: descriptor} for _ in range(count)]
    if caption:
        items.insert(0, {"type": 1, "text_item": {"text": caption}})
    return {
        "message_id": "poll-1",
        "from_user_id": "sender",
        "session_id": "session",
        "context_token": "reply-secret",
        "item_list": items,
    }


@pytest.mark.parametrize(
    ("kind", "encoding"), [(2, "raw"), (2, "image_override"), (2, "plain"), (4, "raw"), (4, "hex"), (5, "hex")]
)
@pytest.mark.parametrize("caption", ["", "review this"])
async def test_ilink_processor_stores_decrypted_refs_without_credentials(intake, seen_before, kind, encoding, caption):
    poll, wire, replay, accept, _ = intake
    plaintext = b"original-office-image-video"
    wire.payload = (
        plaintext if encoding == "plain" else AES.new(b"0123456789abcdef", AES.MODE_ECB).encrypt(pad(plaintext, 16))
    )
    await wechat_message_processor.process_wechat_message(poll.agent_id, message(kind, encoding, caption=caption), poll)
    native, accepted = replay.await_args.args[0], accept.await_args.args[0]
    assert accepted.fingerprint() == native.fingerprint()
    assert native.text == caption
    assert native.media_ids
    attachment = accepted.attachments[0]
    assert await facade.get_storage_backend().read_bytes(f"{poll.agent_id}/{attachment.path}") == plaintext
    assert attachment.name == attachment.path.rsplit("/", 1)[1]
    assert "/" not in attachment.name
    content = accept.await_args.kwargs["saved_content"]
    assert content == f"{caption}\n[file:{attachment.path}]".strip()
    assert "secret" not in repr(accepted) + content
    assert wire.requests[0].url.host == "novac2c.cdn.weixin.qq.com"
    assert wire.requests[0].url.params["encrypted_query_param"] == "signed+query/secret"
    assert "authorization" not in wire.requests[0].headers
    seen_before.assert_not_awaited()


@pytest.mark.parametrize("gate", ["replay", "authorization", "missing_context", "missing_token"])
async def test_ilink_media_auth_and_replay_precede_downloads(intake, gate):
    poll, wire, replay, accept, context = intake
    raw = message()
    if gate == "replay":
        replay.return_value = True
    if gate == "authorization":
        replay.side_effect = HTTPException(403, "revoked")
    if gate == "missing_context":
        raw.pop("context_token")
    if gate == "missing_token":
        poll = replace(poll, token="")
    if gate == "authorization":
        with pytest.raises(HTTPException):
            await wechat_message_processor.process_wechat_message(poll.agent_id, raw, poll)
    else:
        await wechat_message_processor.process_wechat_message(poll.agent_id, raw, poll)
    assert wire.requests == []
    accept.assert_not_awaited()
    context.assert_not_awaited()


async def test_ilink_media_without_a_message_id_is_skipped_with_a_warning_before_any_work(intake, monkeypatch):
    poll, wire, replay, accept, context = intake
    logs = Mock()
    monkeypatch.setattr(wechat_message_processor, "logger", logs)
    raw = message()
    raw["message_id"] = ""
    await wechat_message_processor.process_wechat_message(poll.agent_id, raw, poll)
    logs.warning.assert_called_once()
    assert wire.requests == []
    replay.assert_not_awaited()
    context.assert_not_awaited()
    accept.assert_not_awaited()


@pytest.mark.parametrize("stage", ["replay", "accept"])
async def test_ilink_media_from_an_unlinked_sender_is_skipped_with_an_info_log_and_nothing_raised(
    intake, monkeypatch, stage
):
    poll, wire, replay, accept, _ = intake
    wire.payload = AES.new(b"0123456789abcdef", AES.MODE_ECB).encrypt(pad(b"file", 16))
    logs = Mock()
    monkeypatch.setattr(wechat_message_processor, "logger", logs)
    {"replay": replay, "accept": accept}[stage].side_effect = ChannelUserResolutionError("unlinked")
    await wechat_message_processor.process_wechat_message(poll.agent_id, message(), poll)
    logs.info.assert_called_once()
    logs.warning.assert_not_called()
    # An unlinked sender is refused by the replay check before the file is fetched.
    assert len(wire.requests) == (0 if stage == "replay" else 1)


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/private",
        "https://attacker.example/a",
        "https://novac2c.cdn.weixin.qq.com.evil/a",
        "http://novac2c.cdn.weixin.qq.com/a",
    ],
)
async def test_ilink_full_url_is_pinned_to_provider_origin(intake, url):
    poll, wire, _, accept, _ = intake
    raw = message(url=url)
    with pytest.raises(OutboundPolicyError):
        await wechat_message_processor.process_wechat_message(poll.agent_id, raw, poll)
    assert wire.requests == []
    accept.assert_not_awaited()


@pytest.mark.parametrize("failure", ["unreachable", "redirect", "provider", "crypto", "storage"])
async def test_ilink_provider_crypto_and_storage_failures_propagate_and_are_never_rejected(
    intake, rejections, monkeypatch, failure
):
    poll, wire, _, accept, _ = intake
    wire.payload = AES.new(b"0123456789abcdef", AES.MODE_ECB).encrypt(pad(b"payload", 16))
    expected = HTTPException
    if failure == "unreachable":

        def unreachable(request):
            wire.requests.append(request)
            raise httpx.ConnectError("cdn unreachable", request=request)

        monkeypatch.setattr(
            wechat_media,
            "public_http_client",
            lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(unreachable)),
        )
        expected = httpx.ConnectError
    if failure == "redirect":
        wire.status, wire.headers, expected = 302, {"Location": "https://attacker.example/steal"}, httpx.HTTPStatusError
    if failure == "provider":
        wire.status, expected = 500, httpx.HTTPStatusError
    if failure == "crypto":
        wire.payload, expected = b"broken-ciphertext", ValueError
    if failure == "storage":
        monkeypatch.setattr(
            facade.get_storage_backend(), "create_bytes_if_absent", AsyncMock(side_effect=HTTPException(507, "quota"))
        )
    with pytest.raises(expected):
        await wechat_message_processor.process_wechat_message(poll.agent_id, message(), poll)
    assert len(wire.requests) == 1
    accept.assert_not_awaited()
    rejections.assert_not_awaited()


@pytest.mark.parametrize("overflow", [False, True])
async def test_ilink_image_exact_10mib_limit_after_decryption(intake, overflow):
    poll, wire, _, accept, _ = intake
    plaintext = b"x" * (10 * 1024 * 1024 + int(overflow))
    wire.payload = AES.new(b"0123456789abcdef", AES.MODE_ECB).encrypt(pad(plaintext, 16))
    await wechat_message_processor.process_wechat_message(poll.agent_id, message(2), poll)
    event = accept.await_args.args[0]
    assert len(event.attachments) == (0 if overflow else 1)
    if overflow:
        assert "skipped" in accept.await_args.kwargs["saved_content"]


@pytest.mark.parametrize("cap", ["count", "event"])
async def test_ilink_count_and_50mib_event_limits_stop_more_downloads(intake, cap):
    poll, wire, _, accept, _ = intake
    count = 11 if cap == "count" else 6
    wire.payload = b"x" if cap == "count" else b"x" * (10 * 1024 * 1024)
    await wechat_message_processor.process_wechat_message(poll.agent_id, message(2, "plain", count=count), poll)
    event = accept.await_args.args[0]
    assert len(wire.requests) == len(event.attachments) == (10 if cap == "count" else 5)
    assert len({item.path for item in event.attachments}) == len(event.attachments)
    assert "skipped" in accept.await_args.kwargs["saved_content"]


async def test_ilink_limit_stops_downloads_keeps_the_caption_and_the_original_fingerprint(intake, monkeypatch):
    # Given: a caption with three small images and a limit of two
    poll, wire, replay, accept, _ = intake
    set_attachment_limit(monkeypatch, 2)
    wire.payload = b"x"
    # When
    await wechat_message_processor.process_wechat_message(
        poll.agent_id, message(2, "plain", count=3, caption="question first"), poll
    )
    # Then: only two downloads and stored files, the caption first and one notice last
    native = replay.await_args.args[0]
    event = accept.await_args.args[0]
    assert len(wire.requests) == len(event.attachments) == 2
    assert accept.await_args.kwargs["saved_content"] == "\n".join(
        ["question first", *(f"[file:{item.path}]" for item in event.attachments), skipped_attachments_note(1)]
    )
    assert accept.await_args.kwargs["content"] == accept.await_args.kwargs["saved_content"]
    # And: the receipt still sees all three images
    assert len(native.media_ids) == 3
    assert event.fingerprint() == native.fingerprint()


@pytest.mark.parametrize("storage_fails", [False, True])
async def test_poll_cursor_commits_only_after_media_storage(intake, monkeypatch, storage_fails):
    poll, wire, _, accept, _ = intake
    wire.payload = AES.new(b"0123456789abcdef", AES.MODE_ECB).encrypt(pad(b"file", 16))
    manager = wechat_channel.WeChatPollManager()
    monkeypatch.setattr(wechat_channel.channel_config_dao, "poll_state", AsyncMock(return_value=poll))
    monkeypatch.setattr(manager, "_set_connected", AsyncMock())
    record = AsyncMock(return_value=True)
    monkeypatch.setattr(wechat_channel.channel_config_dao, "record_poll", record)
    monkeypatch.setattr(
        manager,
        "_fetch_updates",
        AsyncMock(side_effect=[{"get_updates_buf": "next", "msgs": [message()]}, asyncio.CancelledError()]),
    )
    if storage_fails:
        monkeypatch.setattr(
            facade.get_storage_backend(), "create_bytes_if_absent", AsyncMock(side_effect=HTTPException(507, "quota"))
        )
        monkeypatch.setattr(wechat_channel.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await manager._run_client(poll.agent_id)
    if storage_fails:
        record.assert_not_awaited()
        accept.assert_not_awaited()
    else:
        record.assert_awaited_once_with(poll, cursor="next")
        assert accept.await_args.args[0].attachments


MALFORMED = [
    pytest.param({"kind": 4, "defect": "no_cdn_reference"}, "invalid_descriptor", id="no-cdn-reference"),
    pytest.param({"kind": 2, "defect": "media_not_an_object"}, "invalid_descriptor", id="media-not-an-object"),
    pytest.param({"kind": 2, "defect": "hex_key_too_short"}, "invalid_key", id="image-hex-key-too-short"),
    pytest.param({"kind": 2, "defect": "hex_key_not_hex"}, "invalid_key", id="image-hex-key-not-hex"),
    pytest.param({"kind": 2, "defect": "hex_key_not_string"}, "invalid_key", id="image-hex-key-not-string"),
    pytest.param({"kind": 2, "defect": "base64_key_not_string"}, "invalid_key", id="image-base64-key-not-string"),
    pytest.param({"kind": 4, "defect": "base64_key_malformed"}, "invalid_key", id="base64-key-malformed"),
    pytest.param({"kind": 5, "defect": "base64_key_too_short"}, "invalid_key", id="base64-key-too-short"),
    pytest.param({"kind": 4, "defect": "base64_key_too_long"}, "invalid_key", id="base64-key-too-long"),
    pytest.param({"kind": 4, "key_encoding": "plain"}, "invalid_key", id="file-without-a-key"),
    pytest.param({"kind": 5, "key_encoding": "plain"}, "invalid_key", id="video-without-a-key"),
]


@pytest.mark.parametrize(("shape", "reason"), MALFORMED)
@pytest.mark.parametrize("caption", ["", "review this"])
async def test_ilink_a_permanently_malformed_message_is_identified_then_rejected_once_without_a_fetch(
    intake, rejections, seen_before, shape, reason, caption
):
    poll, wire, replay, accept, context = intake
    steps = Mock()
    for name, step in (("gate", replay), ("seen_before", seen_before), ("context", context), ("reject", rejections)):
        steps.attach_mock(step, name)
    await wechat_message_processor.process_wechat_message(poll.agent_id, message(caption=caption, **shape), poll)
    assert [call[0] for call in steps.mock_calls] == ["gate", "seen_before", "context", "reject"]
    seen_before.assert_awaited_once_with(poll, event_key="bot-app:session:poll-1")
    rejections.assert_awaited_once_with(poll, event_key="bot-app:session:poll-1", reason=reason)
    native = replay.await_args.args[0]
    assert native.event_key == "bot-app:session:poll-1"
    assert native.fingerprint() != replace(native, kind="text", media_ids=()).fingerprint()
    assert wire.requests == []
    accept.assert_not_awaited()


async def test_ilink_a_message_whose_rejection_is_already_stored_is_a_replay_that_writes_nothing(
    intake, rejections, seen_before
):
    poll, wire, replay, accept, context = intake
    seen_before.return_value = True
    await wechat_message_processor.process_wechat_message(poll.agent_id, message(2, defect="hex_key_too_short"), poll)
    replay.assert_awaited_once()
    seen_before.assert_awaited_once_with(poll, event_key="bot-app:session:poll-1")
    context.assert_not_awaited()
    rejections.assert_not_awaited()
    accept.assert_not_awaited()
    assert wire.requests == []


async def test_ilink_one_malformed_item_rejects_the_whole_message_so_no_partial_turn_is_accepted(intake, rejections):
    poll, wire, _, accept, _ = intake
    raw = message(4, caption="review this")
    raw["item_list"].append(message(2, defect="hex_key_too_short")["item_list"][0])
    await wechat_message_processor.process_wechat_message(poll.agent_id, raw, poll)
    rejections.assert_awaited_once_with(poll, event_key="bot-app:session:poll-1", reason="invalid_key")
    assert wire.requests == []
    accept.assert_not_awaited()


@pytest.mark.parametrize(
    "gate",
    [
        "unlinked",
        "forbidden",
        "login_changed",
        "conflict",
        "no_message_id",
        "no_context_token",
        "own_message",
        "no_token",
    ],
)
async def test_ilink_a_malformed_message_is_rejected_only_where_a_valid_one_would_be_accepted(
    intake, rejections, seen_before, gate
):
    poll, wire, replay, accept, context = intake
    raw, expected = message(2, defect="hex_key_too_short"), None
    if gate == "unlinked":
        replay.side_effect = ChannelUserResolutionError("unlinked")
    if gate == "forbidden":
        replay.side_effect, expected = HTTPException(403, "revoked"), HTTPException
    if gate == "login_changed":
        replay.side_effect = submissions.ChannelLoginChangedError()
        expected = wechat_channel.WeChatLoginChangedError
    if gate == "conflict":
        replay.side_effect = submissions.ChannelEventConflictError(poll.config_id, "wechat", "event")
        expected = submissions.ChannelEventConflictError
    if gate == "no_message_id":
        raw["message_id"] = ""
    if gate == "no_context_token":
        raw.pop("context_token")
    if gate == "own_message":
        raw["from_user_id"] = poll.app_id
    if gate == "no_token":
        poll = replace(poll, token="")
    if expected is None:
        await wechat_message_processor.process_wechat_message(poll.agent_id, raw, poll)
    else:
        with pytest.raises(expected):
            await wechat_message_processor.process_wechat_message(poll.agent_id, raw, poll)
    seen_before.assert_not_awaited()
    rejections.assert_not_awaited()
    context.assert_not_awaited()
    accept.assert_not_awaited()
    assert wire.requests == []


@pytest.mark.parametrize(
    "failure",
    [wechat_channel.WeChatLoginChangedError(), OSError("database unavailable")],
    ids=["relink", "database"],
)
async def test_ilink_a_rejection_that_cannot_be_stored_propagates_so_the_page_is_not_settled(
    intake, rejections, failure
):
    poll, wire, _, accept, _ = intake
    rejections.side_effect = failure
    with pytest.raises(type(failure)):
        await wechat_message_processor.process_wechat_message(
            poll.agent_id, message(2, defect="hex_key_too_short"), poll
        )
    assert wire.requests == []
    accept.assert_not_awaited()


async def test_ilink_a_rejection_and_its_log_line_carry_no_token_url_key_or_text(intake, rejections, monkeypatch):
    poll, *_ = intake
    logs = Mock()
    monkeypatch.setattr(wechat_message_processor, "logger", logs)
    raw = message(2, defect="hex_key_too_short", caption="private caption")
    await wechat_message_processor.process_wechat_message(poll.agent_id, raw, poll)
    recorded = repr(rejections.await_args_list) + repr(logs.mock_calls)
    logs.warning.assert_called_once()
    for secret in ("bot-secret", "reply-secret", "signed+query/secret", "0a0a0a0a", "private caption"):
        assert secret not in recorded
