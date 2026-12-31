"""What a proactive DingTalk or Slack send proves, and the lease check right before it leaves the engine."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from tests.channel_wire_fixtures import (
    DINGTALK_ACK,
    DINGTALK_TOKEN,
    SLACK_OPEN,
    Route,
    configure_offline_providers,
    dingtalk,
    failing,
    reply,
    slack,
)

from app.core.domain.okr import CollectionDeliveryStatus as Status
from app.core.json_types import JsonObject
from app.core.logging import logger
from app.records.org import OrgMemberRecord
from app.services import dingtalk_service, okr_collection_run, wecom_service
from app.services.agent_tool_exec import channel_provider_chat, channel_provider_im
from app.services.agent_tool_exec.channel_messaging import ChannelSender
from app.services.channels.outbound_errors import retry_at
from im_token_cache_fakes import captured_app_log

MEMBER = OrgMemberRecord(id=uuid4(), name="Eve", external_id="UEVE")


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_offline_providers(monkeypatch)


def outcome(result: str) -> Status:
    return okr_collection_run._outcome(result, 1).status


async def send_dingtalk() -> str:
    return await channel_provider_im._send_dingtalk_message(uuid4(), "Eve", "report your OKR", MEMBER)


@pytest.mark.parametrize(
    "answer",
    [
        failing(httpx.ReadTimeout),
        failing(httpx.RemoteProtocolError),
        reply(503, {"message": "unavailable"}),
        reply(200, {}),
        reply(200, {"processQueryKey": "query", "invalidStaffIdList": ["UEVE"]}),
        reply(200, {"processQueryKey": "query", "flowControlledStaffIdList": ["UEVE"]}),
    ],
    ids=["read-timeout", "connection-dropped", "server-error", "no-ack", "invalid-staff", "flow-controlled"],
)
async def test_a_dingtalk_post_that_may_have_been_delivered_is_uncertain_and_never_repeated(
    monkeypatch: pytest.MonkeyPatch, answer: Route
) -> None:
    wire = dingtalk(monkeypatch, batchSend=answer)

    result = await send_dingtalk()

    assert outcome(result) is Status.UNCERTAIN
    assert wire.count("batchSend") == 1


@pytest.mark.parametrize(
    ("routes", "posted"),
    [
        ({"batchSend": reply(403, {"code": "Forbidden.AccessDenied", "message": "no permission"})}, 1),
        ({"batchSend": reply(400, {"code": "InvalidParameter", "message": "bad userId"})}, 1),
        ({"batchSend": failing(httpx.ConnectError)}, 1),
        ({"gettoken": reply(200, {"errcode": 40001, "errmsg": "invalid appkey"})}, 0),
        ({"gettoken": failing(httpx.ConnectTimeout)}, 0),
    ],
    ids=["forbidden", "bad-request", "never-connected", "token-refused", "token-never-connected"],
)
async def test_a_dingtalk_refusal_or_unsent_request_stays_retryable(
    monkeypatch: pytest.MonkeyPatch, routes: dict[str, Route], posted: int
) -> None:
    wire = dingtalk(monkeypatch, **routes)

    result = await send_dingtalk()

    assert outcome(result) is Status.PENDING
    assert wire.count("batchSend") == posted


async def test_an_acknowledged_dingtalk_post_is_the_only_one_credited(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = dingtalk(monkeypatch)

    result = await send_dingtalk()

    assert outcome(result) is Status.SENT
    assert wire.count("batchSend") == 1


async def test_dingtalk_checks_the_lease_after_the_token_and_right_before_the_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = dingtalk(monkeypatch)

    with wire.fenced(MEMBER.id):
        result = await send_dingtalk()

    assert outcome(result) is Status.SENT
    assert wire.events == ["gettoken", "lease", "batchSend"]


async def test_dingtalk_posts_nothing_once_the_lease_is_lost_while_the_token_is_minted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = dingtalk(monkeypatch)

    def mint(request: httpx.Request) -> httpx.Response:
        wire.lose_lease()
        return DINGTALK_TOKEN(request)

    wire.routes["gettoken"] = mint

    with wire.fenced(MEMBER.id):
        result = await send_dingtalk()

    assert not result.startswith("✅")
    assert wire.events == ["gettoken", "lease"]


async def test_an_interactive_dingtalk_send_has_no_lease_to_check(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = dingtalk(monkeypatch)

    result = await send_dingtalk()

    assert result.startswith("✅")
    assert wire.events == ["gettoken", "batchSend"]


@pytest.mark.parametrize(
    ("owner", "function", "send", "provider"),
    [
        (dingtalk_service, "send_dingtalk_message", channel_provider_im._send_dingtalk_message, "DingTalk"),
        (wecom_service, "send_wecom_message", channel_provider_im._send_wecom_message, "WeCom"),
    ],
    ids=["dingtalk", "wecom"],
)
async def test_a_refused_send_logs_the_member_and_the_code_and_no_recipient_or_reply(
    monkeypatch: pytest.MonkeyPatch, owner: ModuleType, function: str, send: ChannelSender, provider: str
) -> None:
    # Given a provider whose reply names the recipient.
    agent_id, member = uuid4(), OrgMemberRecord(id=uuid4(), name="Eve marker-42", external_id="marker-42")
    reply_body = {"errcode": 40078, "errmsg": "marker-42 is blocked", "invaliduser": "marker-42"}
    monkeypatch.setattr(owner, function, AsyncMock(return_value=reply_body))

    # When the send is refused.
    with captured_app_log() as log:
        result = await send(agent_id, member.name, "text marker-42", member)

    # Then the one line leads to the member and holds the provider's code, and the answer keeps the reason.
    assert "marker-42" not in "".join(log)
    (line,) = log
    assert all(str(fact) in line for fact in (agent_id, member.id, "errcode=40078"))
    assert result == f"❌ {provider} send failed: marker-42 is blocked"


async def _robot_message() -> JsonObject:
    return await dingtalk_service.send_dingtalk_v1_robot_oto_message("app", "secret", ["marker-42"], "text marker-42")


async def _work_notice() -> JsonObject:
    body: JsonObject = {"msgtype": "text", "text": {"content": "text marker-42"}}
    return await dingtalk_service.send_dingtalk_corp_conversation("app", "secret", "marker-42", body, "7")


async def _wecom_message() -> JsonObject:
    return await wecom_service.send_wecom_message("corp", "secret", "marker-42", "text marker-42", "1000002")


REFUSED: dict[str, object] = {"errcode": 40003, "errmsg": "marker-42 is blocked", "invaliduser": "marker-42"}


@pytest.mark.parametrize(
    ("send", "endpoint", "answer", "fact"),
    [
        (_robot_message, "batchSend", DINGTALK_ACK, "1 recipient(s), processQueryKey=query"),
        (
            _robot_message,
            "batchSend",
            reply(403, {"code": "Forbidden", "message": "marker-42"}),
            "HTTP 403 code=Forbidden",
        ),
        (_robot_message, "batchSend", failing(httpx.ConnectError), "ConnectError"),
        (_work_notice, "asyncsend_v2", reply(200, REFUSED), "HTTP 200 errcode=40003"),
        (_work_notice, "asyncsend_v2", failing(httpx.ConnectError), "ConnectError"),
        (_wecom_message, "send", reply(200, {"errcode": 0, "msgid": "msg-7"}), "msgid=msg-7"),
        (_wecom_message, "send", reply(200, REFUSED), "HTTP 200 errcode=40003"),
    ],
    ids=[
        "robot-sent",
        "robot-refused",
        "robot-unsent",
        "notice-refused",
        "notice-unsent",
        "wecom-sent",
        "wecom-refused",
    ],
)
async def test_a_provider_send_is_logged_by_status_and_code_without_recipient_or_reply(
    monkeypatch: pytest.MonkeyPatch,
    send: Callable[[], Awaitable[JsonObject]],
    endpoint: str,
    answer: Route,
    fact: str,
) -> None:
    # Given a recipient and a reply that carry a marker.
    _ = dingtalk(monkeypatch, **{endpoint: answer})

    # When the message is sent.
    with captured_app_log() as log:
        _ = await send()

    # Then the one line holds what the provider answered, without the recipient or the provider's text.
    output = "".join(log)
    assert "marker-42" not in output
    assert "transport failure" not in output
    (line,) = log
    assert fact in line


@pytest.mark.parametrize(
    "mint",
    [dingtalk_service.get_dingtalk_access_token, wecom_service.get_wecom_access_token],
    ids=["dingtalk", "wecom"],
)
async def test_a_refused_token_is_logged_by_status_and_code_and_returned_with_the_providers_text(
    monkeypatch: pytest.MonkeyPatch, mint: Callable[[str, str], Awaitable[JsonObject]]
) -> None:
    # Given a provider that refuses the app credentials with a text that carries a marker.
    refusal: dict[str, object] = {"errcode": 40013, "errmsg": "marker-42 is blocked"}
    _ = dingtalk(monkeypatch, gettoken=reply(200, refusal))

    # When a token is asked for.
    with captured_app_log() as log:
        result = await mint("app", "secret")

    # Then the caller gets the provider's text, and the log only its codes.
    assert result == refusal
    assert "marker-42" not in "".join(log)
    (line,) = log
    assert line.endswith("Failed to get access_token: HTTP 200 errcode=40013\n")


# A name, because a logged traceback quotes the source lines of its frames.
CREDENTIAL = "credential-42"
SECRET_TOKEN = reply(200, {"errcode": 0, "access_token": CREDENTIAL, "expires_in": 7200})


async def _dingtalk_token() -> JsonObject:
    return await dingtalk_service.get_dingtalk_access_token("app", CREDENTIAL, strict=True)


async def _wecom_token() -> JsonObject:
    return await wecom_service.get_wecom_access_token("corp", CREDENTIAL, strict=True)


async def _strict_wecom_message() -> JsonObject:
    return await wecom_service.send_wecom_message("corp", "secret", "UEVE", "report", "1000002", strict=True)


@pytest.mark.parametrize("status", [401, 500])
@pytest.mark.parametrize(
    ("call", "endpoint", "provider"),
    [
        (_dingtalk_token, "gettoken", "DingTalk"),
        (_wecom_token, "gettoken", "WeCom"),
        (_strict_wecom_message, "send", "WeCom"),
    ],
    ids=["dingtalk-token", "wecom-token", "wecom-send"],
)
async def test_a_failed_strict_call_keeps_its_answer_and_never_names_the_credential_in_its_url(
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[], Awaitable[JsonObject]],
    endpoint: str,
    provider: str,
    status: int,
) -> None:
    # Given a provider that takes the app secret or the access token in the URL and refuses the call.
    requests: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, headers={"Retry-After": "900"}, json={})

    _ = dingtalk(monkeypatch, **{"gettoken": SECRET_TOKEN, endpoint: refuse})

    # When the call fails and its error is logged with a traceback.
    with captured_app_log() as log:
        with pytest.raises(httpx.HTTPStatusError) as failure:
            _ = await call()
        logger.opt(exception=failure.value).error("Provider call failed")

    # Then the text names the provider and the status only, and the answer is still there to judge.
    assert [CREDENTIAL in str(request.url) for request in requests] == [True]
    assert CREDENTIAL not in "".join(log)
    assert str(failure.value) == f"{provider} answered HTTP {status}"
    assert failure.value.response.status_code == status
    now = datetime.now(UTC)
    assert retry_at(failure.value, now) == now + timedelta(seconds=900)


async def test_a_failed_wecom_send_answers_the_model_without_the_access_token(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a send under a lease, which WeCom answers with a server error.
    config = SimpleNamespace(app_id="corp", app_secret="secret", extra_config={"wecom_agent_id": "7"})
    lookup = AsyncMock(return_value=config)
    monkeypatch.setattr(channel_provider_im.channel_config_dao, "get_configured_for_agent", lookup)
    wire = dingtalk(monkeypatch, gettoken=SECRET_TOKEN, send=reply(500, {}))

    # When the tool reports it.
    with captured_app_log() as log, wire.fenced(MEMBER.id):
        result = await channel_provider_im._send_wecom_message(uuid4(), "Eve", "report", MEMBER)

    # Then neither the answer nor the log holds the token.
    assert CREDENTIAL not in result + "".join(log)
    assert result == "❌ WeCom message error: WeCom answered HTTP 500"


async def send_slack(text: str = "report your OKR") -> str:
    return await channel_provider_chat._send_slack_message(uuid4(), "Eve", text, MEMBER)


@pytest.mark.parametrize("error", ["channel_not_found", "is_archived", "ratelimited", "not_in_channel", "msg_too_long"])
async def test_a_slack_ok_false_is_a_refusal_that_is_never_credited_and_stays_retryable(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    wire = slack(monkeypatch, **{"chat.postMessage": reply(200, {"ok": False, "error": error})})

    result = await send_slack()

    assert not result.startswith("✅")
    assert outcome(result) is Status.PENDING
    assert error in result
    assert wire.count("chat.postMessage") == 1


@pytest.mark.parametrize(
    "answer",
    [
        reply(200, {"ok": False, "error": "internal_error"}),
        reply(200, {"ok": False, "error": "fatal_error"}),
        reply(200, {"ok": False}),
        reply(500, {"ok": False, "error": "service_unavailable"}),
        reply(200, {}),
        failing(httpx.ReadTimeout),
    ],
    ids=["internal-error", "fatal-error", "no-reason", "server-error", "no-answer", "read-timeout"],
)
async def test_a_slack_post_that_may_have_been_accepted_is_uncertain_and_never_repeated(
    monkeypatch: pytest.MonkeyPatch, answer: Route
) -> None:
    wire = slack(monkeypatch, **{"chat.postMessage": answer})

    result = await send_slack()

    assert outcome(result) is Status.UNCERTAIN
    assert wire.count("chat.postMessage") == 1


async def test_a_slack_message_refused_after_its_first_part_was_posted_is_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import slack as slack_api

    monkeypatch.setattr(slack_api, "SLACK_MSG_LIMIT", 4)
    posts = iter([reply(200, {"ok": True}), reply(200, {"ok": False, "error": "ratelimited"})])
    wire = slack(monkeypatch, **{"chat.postMessage": lambda request: next(posts)(request)})

    result = await send_slack("0123456789")

    assert outcome(result) is Status.UNCERTAIN
    assert wire.count("chat.postMessage") == 2


@pytest.mark.parametrize(
    "answer",
    [reply(200, {"ok": False, "error": "user_not_found"}), reply(429, {}), failing(httpx.ConnectTimeout)],
    ids=["refused", "rate-limited", "never-connected"],
)
async def test_a_slack_dm_that_cannot_be_opened_posts_nothing_and_stays_retryable(
    monkeypatch: pytest.MonkeyPatch, answer: Route
) -> None:
    wire = slack(monkeypatch, **{"conversations.open": answer})

    result = await send_slack()

    assert outcome(result) is Status.PENDING
    assert wire.count("chat.postMessage") == 0


async def test_an_ok_true_slack_post_is_the_only_one_credited(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = slack(monkeypatch)

    result = await send_slack()

    assert outcome(result) is Status.SENT
    assert wire.events == ["conversations.open", "chat.postMessage"]


async def test_slack_checks_the_lease_after_the_dm_is_opened_and_right_before_the_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = slack(monkeypatch)

    with wire.fenced(MEMBER.id):
        result = await send_slack()

    assert outcome(result) is Status.SENT
    assert wire.events == ["conversations.open", "lease", "chat.postMessage"]


async def test_slack_posts_nothing_once_the_lease_is_lost_while_the_dm_is_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = slack(monkeypatch)

    def opened(request: httpx.Request) -> httpx.Response:
        wire.lose_lease()
        return SLACK_OPEN(request)

    wire.routes["conversations.open"] = opened

    with wire.fenced(MEMBER.id):
        result = await send_slack()

    assert not result.startswith("✅")
    assert wire.events == ["conversations.open", "lease"]


async def test_an_interactive_slack_send_has_no_lease_to_check(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = slack(monkeypatch)

    result = await send_slack()

    assert result.startswith("✅")
    assert wire.events == ["conversations.open", "chat.postMessage"]
