"""How a failed refresh is classified, for both providers: terminal when retrying cannot help, with the details the
admin route always answered (no database, no network)."""

from __future__ import annotations

from collections.abc import Iterator
from types import ModuleType

import pytest

from app.core.json_types import JsonObject
from app.services import chatgpt_oauth, grok_oauth
from app.services.subscription_boundaries import SubscriptionRefreshError
from subscription_renewal_fakes import CHATGPT, GROK, Kit, stored_row, unreachable_redis

__all__ = ["unreachable_redis"]

# (status, body, terminal): the provider ends the grant for good, or the failure may pass.
CLASSIFIED = [
    pytest.param(400, {"error": "invalid_grant"}, True, id="invalid-grant"),
    pytest.param(400, {"error": "invalid_request"}, True, id="invalid-request"),
    pytest.param(401, {"error": "invalid_client"}, True, id="invalid-client"),
    pytest.param(400, {"error": "unauthorized_client"}, True, id="unauthorized-client"),
    pytest.param(400, {"error": "access_denied"}, True, id="access-denied"),
    pytest.param(400, {"error": "expired_token"}, True, id="expired-token"),
    pytest.param(429, {"error": "invalid_grant"}, False, id="rate-limited"),
    pytest.param(500, {"error": "invalid_grant"}, False, id="server-error-status"),
    pytest.param(503, {"error": "temporarily_unavailable"}, False, id="temporarily-unavailable"),
    pytest.param(500, {"error": "server_error"}, False, id="server-error"),
    # OpenAI answers a refused refresh with a nested error; Codex treats every refresh 401 as permanent.
    pytest.param(
        401, {"error": {"type": "invalid_request_error", "code": "refresh_token_reused"}}, True, id="openai-reused"
    ),
    pytest.param(401, {"error": {"code": "refresh_token_expired"}}, True, id="openai-expired"),
    pytest.param(400, {"error": {"code": "invalid_request"}}, True, id="invalid-request-nested"),
    pytest.param(401, {"error": {"code": "refresh_token_invalidated"}}, True, id="openai-invalidated"),
    pytest.param(400, {"error": "refresh_token_reused"}, True, id="flat-reused"),
    pytest.param(401, {}, True, id="unauthorized-without-a-body"),
    pytest.param(403, {"error": {"code": "refresh_token_reused"}}, True, id="forbidden-with-a-refresh-code"),
    pytest.param(403, {}, False, id="forbidden-without-a-code"),
    pytest.param(429, {"error": {"code": "refresh_token_reused"}}, False, id="rate-limited-nested"),
    pytest.param(500, {"error": {"code": "refresh_token_reused"}}, False, id="server-error-nested"),
    pytest.param(400, {"error": {"code": "something_else"}}, False, id="unknown-nested-code"),
    pytest.param(400, {"error": {"message": "no code"}}, False, id="nested-without-a-code"),
    pytest.param(400, {"error": "unlisted_error"}, False, id="unknown-error"),
    pytest.param(502, {}, False, id="bad-gateway-without-a-body"),
]
OAUTH = [pytest.param(grok_oauth, id="grok"), pytest.param(chatgpt_oauth, id="chatgpt")]


class Transport:
    """The provider's token endpoint: answers every post with one status and body and records the posts."""

    def __init__(self, status: int, body: JsonObject) -> None:
        self.status: int = status
        self.body: JsonObject = body
        self.calls: list[dict[str, str]] = []

    async def post_form(self, url: str, data: dict[str, str]) -> tuple[int, JsonObject]:
        self.calls.append(data)
        return self.status, self.body


@pytest.fixture(autouse=True)
def installed_transports() -> Iterator[None]:
    yield
    grok_oauth.set_grok_oauth_transport(None)
    chatgpt_oauth.set_chatgpt_oauth_transport(None)


def install(kit: Kit, transport: Transport) -> None:
    if kit is GROK:
        grok_oauth.set_grok_oauth_transport(transport)
    else:
        chatgpt_oauth.set_chatgpt_oauth_transport(transport)


@pytest.mark.parametrize("oauth", OAUTH)
@pytest.mark.parametrize(("status", "body", "terminal"), CLASSIFIED)
def test_a_token_response_is_terminal_only_when_the_provider_ends_the_grant(
    oauth: ModuleType, status: int, body: JsonObject, terminal: bool
) -> None:
    # When the token endpoint answers a refresh with a failure.
    poll = oauth.interpret_token_response(status, body)

    # Then it is classified once, here.
    assert poll.status != "authorized"
    assert poll.terminal is terminal


@pytest.mark.parametrize("oauth", OAUTH)
def test_a_successful_token_response_is_not_terminal(oauth: ModuleType) -> None:
    poll = oauth.interpret_token_response(200, {"access_token": "access", "refresh_token": "refresh"})

    assert poll.status == "authorized"
    assert poll.terminal is False


@pytest.mark.usefixtures("unreachable_redis")
@pytest.mark.parametrize("kit", [pytest.param(GROK, id="grok"), pytest.param(CHATGPT, id="chatgpt")])
@pytest.mark.parametrize(("status", "body", "terminal"), CLASSIFIED)
async def test_a_refused_refresh_is_a_409_that_says_whether_retrying_can_help(
    kit: Kit, status: int, body: JsonObject, terminal: bool
) -> None:
    # Given a stored login and a provider that refuses its refresh.
    transport = Transport(status, body)
    install(kit, transport)

    # When it is refreshed.
    with pytest.raises(SubscriptionRefreshError) as refused:
        _ = await kit.module.refresh_subscription_model(stored_row(kit))

    # Then the caller sees the same 409 as before, and the loop learns whether to give up.
    assert refused.value.status_code == 409
    assert refused.value.terminal is terminal
    assert len(transport.calls) == 1


@pytest.mark.usefixtures("unreachable_redis")
@pytest.mark.parametrize(
    ("kit", "detail"),
    [
        pytest.param(GROK, "Grok subscription has no refresh token; connect again", id="grok"),
        pytest.param(CHATGPT, "ChatGPT subscription has no refresh token; connect again", id="chatgpt"),
    ],
)
async def test_a_row_without_a_refresh_token_is_terminal_and_never_reaches_the_provider(kit: Kit, detail: str) -> None:
    # Given a login that stored no refresh token.
    transport = Transport(200, {})
    install(kit, transport)
    row = stored_row(kit)
    row.refresh_token_encrypted = None

    # When it is refreshed.
    with pytest.raises(SubscriptionRefreshError) as refused:
        _ = await kit.module.refresh_subscription_model(row)

    # Then it is a terminal 409 with the old detail, and the provider was not asked.
    assert (refused.value.status_code, refused.value.detail, refused.value.terminal) == (409, detail, True)
    assert transport.calls == []


@pytest.mark.usefixtures("unreachable_redis")
@pytest.mark.parametrize(
    ("kit", "body", "detail"),
    [
        pytest.param(
            GROK,
            {"error": "invalid_grant", "error_description": "Token revoked"},
            "Token revoked",
            id="grok-description",
        ),
        pytest.param(GROK, {"error": "invalid_client"}, "invalid_client", id="grok-error-code"),
        pytest.param(
            CHATGPT, {"error": "invalid_grant"}, "ChatGPT authorization expired; connect again", id="chatgpt-expired"
        ),
        pytest.param(CHATGPT, {"error": "server_error"}, "ChatGPT token request failed", id="chatgpt-failed"),
    ],
)
async def test_the_refusal_detail_is_what_the_admin_route_always_returned(
    kit: Kit, body: JsonObject, detail: str
) -> None:
    # Given a provider that refuses the refresh.
    install(kit, Transport(400, body))

    # When an admin refreshes.
    with pytest.raises(SubscriptionRefreshError) as refused:
        _ = await kit.module.refresh_subscription_model(stored_row(kit))

    # Then the 409 carries the same detail as before the failure was typed.
    assert refused.value.detail == detail
