"""A failed SDK callback answers DingTalk with one fixed message and logs the error type alone: nothing raised leaves."""

import json
from uuid import uuid4

import dingtalk_stream
from tests.test_dingtalk_acceptance_ack import acknowledge, bot_message

from app.api import dingtalk
from im_token_cache_fakes import captured_app_log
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
