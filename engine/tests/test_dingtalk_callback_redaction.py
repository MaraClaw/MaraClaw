"""What a DingTalk stream logs and answers: ids, lengths, codes and error types, never a sender, a text or a file name."""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import dingtalk_stream
import httpx
import pytest
from tests.channel_wire_fixtures import dingtalk as dingtalk_wire, failing, reply
from tests.test_dingtalk_acceptance_ack import acknowledge, bot_message

from app.api import dingtalk
from app.services import dingtalk_reaction, dingtalk_stream as stream_service, dingtalk_token
from im_token_cache_fakes import captured_app_log, install_token_cache
from stream_source_fixtures import connection_config

CANARY = "canary-member-9f31"


async def test_failed_acceptance_answers_with_one_fixed_message_and_logs_only_the_error_type(monkeypatch, capsys):
    # Given: two acceptances failing differently, each with an error that carries an identifier
    agent_id = uuid4()
    connection_config(monkeypatch, agent_id, "dingtalk")
    failures = iter([RuntimeError(f"member {CANARY} failed"), KeyError(CANARY)])

    async def refuse(**_kwargs):
        raise next(failures)

    monkeypatch.setattr(dingtalk, "process_dingtalk_message", refuse)
    # When
    with captured_app_log() as log:
        acknowledgements = await acknowledge(
            monkeypatch, agent_id, [bot_message("text", msgId="native-1"), bot_message("text", msgId="native-2")]
        )
    # Then: DingTalk gets the failure code and the same answer both times, with nothing of either error in it
    assert [ack["code"] for ack in acknowledgements] == [dingtalk_stream.AckMessage.STATUS_SYSTEM_EXCEPTION] * 2
    assert acknowledgements[0]["data"] == acknowledgements[1]["data"]
    assert CANARY not in json.dumps(acknowledgements)
    # And: neither the log nor stderr holds an error's text or a traceback, and the log still names each type
    output = "\n".join(log) + capsys.readouterr().err
    assert CANARY not in output
    assert "Traceback" not in output
    assert all(name in output for name in ("RuntimeError", "KeyError"))


async def test_a_received_text_is_logged_by_agent_and_length_without_sender_or_text(monkeypatch):
    # Given: a text message whose sender and content carry an identifier
    agent_id = uuid4()
    connection_config(monkeypatch, agent_id, "dingtalk")
    monkeypatch.setattr(dingtalk, "process_dingtalk_message", AsyncMock())
    message = bot_message("text", CANARY, msgId="native-1", senderStaffId=CANARY)
    # When
    with captured_app_log() as log:
        _ = await acknowledge(monkeypatch, agent_id, [message])
    # Then: both lines lead to the agent, and the text is only measured
    output = "".join(log)
    assert CANARY not in output
    assert f"Received text message for agent {agent_id}" in output
    assert f"Text for agent {agent_id}: {len(CANARY)} characters" in output


@pytest.mark.parametrize(
    ("answer", "facts"),
    [
        (reply(200, {"errcode": 0, "media_id": "media-7"}), ["Uploaded file", "mediaId=media-7"]),
        (reply(200, {"errcode": 40004, "errmsg": CANARY}), ["HTTP 200 errcode=40004"]),
        (failing(httpx.ConnectError), ["ConnectError"]),
        (None, ["file not found"]),
    ],
    ids=["uploaded", "refused", "unsent", "missing"],
)
async def test_a_media_upload_is_logged_without_its_file_name_or_the_reply(monkeypatch, tmp_path, answer, facts):
    # Given: a file named after an identifier
    document = tmp_path / f"{CANARY}.pdf"
    if answer is not None:
        document.write_bytes(b"report")
        dingtalk_wire(monkeypatch, upload=answer)
    monkeypatch.setattr(stream_service.dingtalk_token_manager, "get_token", AsyncMock(return_value="token"))
    # When
    with captured_app_log() as log:
        media_id = await stream_service._upload_dingtalk_media("robot-key-1", "secret", str(document))
    # Then
    output = "".join(log)
    assert CANARY not in output
    assert "transport failure" not in output
    (line,) = log
    assert [fact for fact in ("robot-ke...", *facts) if fact not in line] == []
    assert media_id == ("media-7" if "Uploaded file" in facts else None)


@pytest.mark.parametrize(
    ("answer", "fact"),
    [
        (reply(403, {"code": "Forbidden", "message": CANARY}), "HTTP 403 code=Forbidden"),
        (lambda _request: httpx.Response(502, text=CANARY), "HTTP 502 code=None"),
    ],
    ids=["refused", "unreadable"],
)
async def test_a_refused_reaction_is_logged_by_status_and_code_without_the_reply(monkeypatch, answer, fact):
    # Given
    dingtalk_wire(monkeypatch, reply=answer)
    monkeypatch.setattr(dingtalk_reaction.dingtalk_token_manager, "get_token", AsyncMock(return_value="token"))
    # When
    with captured_app_log() as log:
        added = await dingtalk_reaction.add_thinking_reaction("robot-key-1", "secret", "message-1", "conversation-1")
    # Then
    assert CANARY not in "".join(log)
    (line,) = log
    assert line.endswith(f"[DingTalk Reaction] Add failed: {fact}\n")
    assert added is False


@pytest.mark.parametrize(
    ("answer", "facts"),
    [
        (reply(200, {"processQueryKey": "query"}), ["Sent file message", "conv_type=1"]),
        (reply(403, {"code": "Forbidden", "message": CANARY}), ["HTTP 403 code=Forbidden"]),
        (reply(200, {"errcode": 40004, "errmsg": CANARY}), ["HTTP 200 code=40004"]),
        (failing(httpx.ConnectError), ["ConnectError"]),
    ],
    ids=["sent", "refused", "refused-with-200", "unsent"],
)
async def test_a_media_send_is_logged_without_its_recipient_or_the_reply(monkeypatch, answer, facts):
    # Given
    dingtalk_wire(monkeypatch, batchSend=answer)
    monkeypatch.setattr(stream_service.dingtalk_token_manager, "get_token", AsyncMock(return_value="token"))
    # When
    with captured_app_log() as log:
        sent = await stream_service._send_dingtalk_media_message(
            "robot-key-1", "secret", CANARY, "media-7", "file", "1", filename=f"{CANARY}.pdf"
        )
    # Then
    output = "".join(log)
    assert CANARY[:16] not in output
    assert "transport failure" not in output
    (line,) = log
    assert [fact for fact in ("robot-ke...", *facts) if fact not in line] == []
    assert sent is ("Sent file message" in facts)


async def test_a_token_reply_without_a_token_is_logged_by_status_and_code(monkeypatch):
    # Given an answer that holds a refusal where the token belongs
    _ = install_token_cache(monkeypatch)
    dingtalk_wire(monkeypatch, accessToken=reply(200, {"code": "invalidClient", "message": CANARY}))
    # When
    with captured_app_log() as log:
        token = await dingtalk_token.DingTalkTokenManager().get_token("robot-key-1", "secret")
    # Then
    assert token is None
    assert CANARY not in "".join(log)
    (line,) = log
    assert line.endswith("[DingTalk Token] Failed to get token: HTTP 200 code=invalidClient\n")
