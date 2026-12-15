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
