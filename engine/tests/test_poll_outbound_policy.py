import socket
import uuid
from datetime import UTC, datetime
from typing import Unpack
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest
from httpcore._backends.anyio import AnyIOBackend

from app.core.json_types import JsonObject
from app.core.outbound_policy import OutboundPolicyError
from app.records.trigger import AgentTriggerRecord
from app.services.trigger_runtime import evaluator
from builtin_keyword_fakes import SocketTypeKeyword
from im_token_cache_fakes import captured_app_log


def _trigger(config: JsonObject) -> AgentTriggerRecord:
    return AgentTriggerRecord(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        name="outbound-poll",
        reason="test",
        is_enabled=True,
        expires_at=None,
        max_fires=None,
        fire_count=0,
        last_fired_at=None,
        cooldown_seconds=0,
        config=config,
        type="poll",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://169.254.169.254/",
        "https://198.18.0.1/",
        "https://benchmark.example/",
        "https://mixed.example/",
        "https://missing.example/",
        "http://2130706433/",
        "http://[::ffff:127.0.0.1]/",
        "ftp://public.example/file",
        "public.example/path",
        "https://user:secret@public.example/",
    ],
)
async def test_poll_blocks_forbidden_destinations_before_client_creation(monkeypatch, url) -> None:
    def resolve(host: str, port: int, **kwargs: Unpack[SocketTypeKeyword]):
        assert kwargs["type"] == socket.SOCK_STREAM
        if host == "missing.example":
            raise socket.gaierror(socket.EAI_NONAME, "not found")
        addresses = ["93.184.216.34", "10.0.0.1"] if host == "mixed.example" else ["198.18.0.1"]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    def forbidden_client(**_kwargs):
        pytest.fail("Blocked destination reached the HTTP client")

    persist = AsyncMock()
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(evaluator, "public_http_client", forbidden_client)
    monkeypatch.setattr(evaluator.agent_trigger_dao, "advance_poll_baseline", persist)

    result = await evaluator.poll_check(_trigger({"url": url}))

    assert result is None
    persist.assert_not_awaited()


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        # A first poll only establishes the baseline, for both fire modes.
        ({}, evaluator.PollObservation(value="ready", expected_seq=0, fire=False)),
        (
            {"fire_on": "match", "match_value": "ready"},
            evaluator.PollObservation(value="ready", expected_seq=0, fire=False),
        ),
        # An unchanged value records nothing.
        ({"_last_value": "ready"}, None),
        ({"_last_value": "ready", "fire_on": "match", "match_value": "ready"}, None),
        # A change fires and carries the sequence the baseline write must still find.
        (
            {"_last_value": "pending", "_poll_seq": 4},
            evaluator.PollObservation(value="ready", expected_seq=4, fire=True),
        ),
        # fire_on=match fires on entering the match value, and only moves the baseline when leaving it or elsewhere.
        (
            {"_last_value": "pending", "fire_on": "match", "match_value": "ready"},
            evaluator.PollObservation(value="ready", expected_seq=0, fire=True),
        ),
        (
            {"_last_value": "pending", "fire_on": "match", "match_value": "other"},
            evaluator.PollObservation(value="ready", expected_seq=0, fire=False),
        ),
    ],
)
async def test_public_poll_returns_observation_without_writing(monkeypatch, state, expected) -> None:
    def resolve(host: str, port: int, **kwargs: Unpack[SocketTypeKeyword]):
        assert host == "public.example"
        return [(socket.AF_INET, kwargs["type"], 6, "", ("93.184.216.34", port))]

    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"result": {"state": "ready"}})

    def client(*, timeout: float, follow_redirects: bool) -> httpx.AsyncClient:
        assert timeout == 10
        assert follow_redirects is False
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=follow_redirects)

    trigger = _trigger(
        {
            "url": "https://public.example/poll",
            "method": "POST",
            "headers": {"X-Poll": "yes"},
            "json_path": "$.result.state",
            **state,
        }
    )
    original = dict(trigger.config)
    writes = {name: AsyncMock() for name in ("get", "update", "advance_poll_baseline")}
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(evaluator, "public_http_client", client)
    for name, write in writes.items():
        monkeypatch.setattr(evaluator.agent_trigger_dao, name, write)

    result = await evaluator.poll_check(trigger)

    assert result == expected
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].headers["X-Poll"] == "yes"
    assert str(requests[0].url) == "https://public.example/poll"
    assert trigger.config == original
    for write in writes.values():
        write.assert_not_awaited()


async def test_poll_connection_policy_error_does_not_persist(monkeypatch) -> None:
    async def validate(url: str) -> str:
        return url

    def blocked_client(**_kwargs):
        raise OutboundPolicyError("Private, local, reserved, or internal network URLs are blocked (127.0.0.1)")

    persist = AsyncMock()
    monkeypatch.setattr(evaluator, "validate_public_url", validate)
    monkeypatch.setattr(evaluator, "public_http_client", blocked_client)
    monkeypatch.setattr(evaluator.agent_trigger_dao, "advance_poll_baseline", persist)

    result = await evaluator.poll_check(_trigger({"url": "https://public.example/poll"}))

    assert result is None
    persist.assert_not_awaited()


@pytest.mark.parametrize("status", [401, 500])
async def test_a_failed_poll_is_logged_by_status_without_the_key_in_its_url(monkeypatch, status) -> None:
    # Given a poll target that takes its API key in the URL and refuses the request.
    url = "https://public.example/poll?api_key=credential-42"
    requests: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status)

    def client(*, timeout: float, follow_redirects: bool) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(refuse), timeout=timeout, follow_redirects=follow_redirects
        )

    monkeypatch.setattr(evaluator, "validate_public_url", AsyncMock(return_value=url))
    monkeypatch.setattr(evaluator, "public_http_client", client)
    trigger = _trigger({"url": url})
    # When
    with captured_app_log() as log:
        result = await evaluator.poll_check(trigger)
    # Then
    assert result is None
    assert [str(request.url) for request in requests] == [url]
    assert "credential-42" not in "".join(log)
    (line,) = log
    assert line.endswith(f"Poll failed for trigger {trigger.id}: Poll target answered HTTP {status}\n")


async def test_a_poll_whose_header_is_refused_is_logged_without_the_value_it_held(monkeypatch) -> None:
    # Given a poll target whose key was saved with a line break, which the real client refuses by quoting the header.
    def resolve(_host: str, port: int, **_kwargs: Unpack[SocketTypeKeyword]):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(AnyIOBackend, "connect_tcp", AsyncMock(return_value=httpcore.AsyncMockStream([])))
    trigger = _trigger(
        {"url": "http://public.example/poll", "headers": {"Authorization": "Bearer POLL-SECRET\n"}},
    )
    # When
    with captured_app_log() as log:
        result = await evaluator.poll_check(trigger)
    # Then
    assert result is None
    assert "POLL-SECRET" not in "".join(log)
    (line,) = log
    assert line.endswith(f"Poll failed for trigger {trigger.id}: LocalProtocolError\n")


async def test_poll_does_not_follow_redirect_or_persist_redirect_response(monkeypatch) -> None:
    async def validate(url: str) -> str:
        return url

    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})

    def client(*, timeout: float, follow_redirects: bool) -> httpx.AsyncClient:
        assert follow_redirects is False
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=follow_redirects)

    persist = AsyncMock()
    monkeypatch.setattr(evaluator, "validate_public_url", validate)
    monkeypatch.setattr(evaluator, "public_http_client", client)
    monkeypatch.setattr(evaluator.agent_trigger_dao, "advance_poll_baseline", persist)

    result = await evaluator.poll_check(_trigger({"url": "https://public.example/poll"}))

    assert result is None
    assert [str(request.url) for request in requests] == ["https://public.example/poll"]
    persist.assert_not_awaited()
