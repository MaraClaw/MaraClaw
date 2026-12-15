"""What a proactive DingTalk or Slack send proves, and the lease check right before it leaves the engine."""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
from tests.channel_wire_fixtures import (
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
from app.records.org import OrgMemberRecord
from app.services import okr_collection_run
from app.services.agent_tool_exec import channel_provider_chat, channel_provider_im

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
