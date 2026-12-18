"""A refresh the provider answers without settling it may have spent the single-use refresh token, so its attempt stays
unresolved and no later caller presents that token again; a refusal, or a request that never left, releases it (both
providers, the real token-endpoint classification behind a fake wire; no network, no PostgreSQL)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from tests.test_enterprise_transaction_boundaries import owned_pool
from tests.test_subscription_refresh_failures import Transport, install, installed_transports
from tests.transaction_pool_fakes import CountingPool

from app.core.json_types import JsonObject
from app.services.subscription_boundaries import SubscriptionRefreshError
from refresh_attempt_fakes import Database, FencedProvider, database, kit, provider
from subscription_renewal_fakes import Kit, clock, stored_row

__all__ = ["clock", "database", "installed_transports", "kit", "owned_pool", "provider"]

# (status, body): an answer that does not say whether the provider spent the refresh token. Every one of them is also
# classified as a failure that may pass, which is what the first caller keeps seeing.
AMBIGUOUS = [
    pytest.param(200, {}, id="success-without-tokens"),
    pytest.param(200, {"access_token": ""}, id="success-with-an-empty-access-token"),
    pytest.param(204, {}, id="no-content"),
    pytest.param(302, {}, id="redirect"),
    pytest.param(500, {}, id="server-error"),
    pytest.param(502, {}, id="bad-gateway"),
    pytest.param(503, {"error": "temporarily_unavailable"}, id="temporarily-unavailable"),
    pytest.param(504, {}, id="gateway-timeout"),
    pytest.param(500, {"error": "invalid_grant"}, id="server-error-with-a-refusal-body"),
    pytest.param(500, {"error": {"code": "refresh_token_reused"}}, id="server-error-with-an-openai-refusal-body"),
]
# (status, body, terminal): the provider refused the request, which spends nothing.
REFUSED = [
    pytest.param(400, {"error": "invalid_grant"}, True, id="invalid-grant"),
    pytest.param(401, {}, True, id="unauthorized"),
    pytest.param(403, {}, False, id="forbidden-without-a-code"),
    pytest.param(429, {"error": "invalid_grant"}, False, id="rate-limited"),
    pytest.param(400, {"error": "unlisted_error"}, False, id="unknown-error"),
]


@pytest.mark.parametrize(("status", "body"), AMBIGUOUS)
async def test_an_answer_that_may_have_spent_the_refresh_token_is_never_replayed(
    kit: Kit, database: Database, owned_pool: CountingPool, status: int, body: JsonObject
) -> None:
    # Given a stored login and a token endpoint whose answer to its refresh does not say whether the token was spent.
    stale = database.add(stored_row(kit))
    wire = Transport(status, body)
    install(kit, wire)

    # When the row is refreshed, and when another caller refreshes it afterwards.
    with pytest.raises(SubscriptionRefreshError) as first:
        _ = await kit.module.refresh_subscription_model(stale)
    with pytest.raises(SubscriptionRefreshError) as again:
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the first caller sees the failure as classified, the second is told to connect again, and the token endpoint
    # was asked once.
    assert (first.value.status_code, first.value.terminal) == (409, False)
    assert (again.value.status_code, again.value.terminal) == (409, True)
    assert len(wire.calls) == 1


@pytest.mark.parametrize(("status", "body", "terminal"), REFUSED)
async def test_a_refusal_releases_the_attempt_for_the_next_caller(
    kit: Kit, database: Database, owned_pool: CountingPool, status: int, body: JsonObject, terminal: bool
) -> None:
    # Given a stored login and a token endpoint that refuses its refresh.
    stale = database.add(stored_row(kit))
    wire = Transport(status, body)
    install(kit, wire)

    # When the row is refreshed, and when another caller refreshes it afterwards.
    with pytest.raises(SubscriptionRefreshError) as first:
        _ = await kit.module.refresh_subscription_model(stale)
    with pytest.raises(SubscriptionRefreshError) as again:
        _ = await kit.module.refresh_subscription_model(stale)

    # Then each caller got the refusal itself and the token endpoint was asked both times.
    assert (first.value.terminal, again.value.terminal) == (terminal, terminal)
    assert len(wire.calls) == 2


async def test_an_http_error_raised_while_sending_is_never_replayed(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given a stored login and a send that fails with an HTTP error nobody can tell the meaning of.
    stale = database.add(stored_row(kit))
    provider.failures = [HTTPException(status_code=502, detail="bad gateway")]

    # When the row is refreshed, and when another caller refreshes it afterwards.
    with pytest.raises(HTTPException):
        _ = await kit.module.refresh_subscription_model(stale)
    with pytest.raises(SubscriptionRefreshError) as again:
        _ = await kit.module.refresh_subscription_model(stale)

    # Then the second caller is told to connect again and the refresh token was presented once.
    assert (again.value.status_code, again.value.terminal) == (409, True)
    assert provider.presented == ["old-refresh"]
