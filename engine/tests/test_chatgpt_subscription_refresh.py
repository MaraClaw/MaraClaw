"""Refresh-token omission preserves credentials while updating access and account."""

from unittest.mock import AsyncMock

import pytest
from tests.test_chatgpt_subscription import _REFRESHED, FakeChatGPTTransport, _model
from tests.test_enterprise_transaction_boundaries import owned_pool

from app.config import get_settings
from app.core.security import decrypt_data, encrypt_data
from app.db.errors import DbError
from app.services import chatgpt_oauth, chatgpt_subscription as handoff
from app.services.subscription_boundaries import SubscriptionRefreshError
from refresh_attempt_fakes import Database, database
from subscription_renewal_fakes import Clock, clock

__all__ = ["clock", "database", "owned_pool"]


async def test_refresh_preserves_refresh_token_when_response_omits_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an encrypted refresh token and a response without a replacement.
    key = get_settings().SECRET_KEY
    refresh = "oa-refresh-retained"
    existing = _model(
        refresh_token_encrypted=encrypt_data(refresh, key),
        oauth_account_id="acct-old",
    )
    transport = FakeChatGPTTransport()
    del transport.token_body["refresh_token"]
    monkeypatch.setattr(chatgpt_oauth, "_transport", transport)
    monkeypatch.setattr(handoff.llm_model_dao, "get", AsyncMock(return_value=existing))
    persist = AsyncMock(return_value=existing)
    monkeypatch.setattr(handoff.llm_model_dao, "update", persist)
    monkeypatch.setattr(handoff, "activate_pool_model_for_tenant", AsyncMock())

    # When the subscription refreshes through the real token parser and encryption.
    await handoff.refresh_subscription_model(existing)

    # Then the old refresh token is persisted alongside new access and account data.
    persist.assert_awaited_once()
    assert persist.await_args is not None
    updates = persist.await_args.kwargs["obj_in"]
    assert decrypt_data(updates["refresh_token_encrypted"], key) == refresh
    assert updates["refresh_token_encrypted"] != refresh
    assert decrypt_data(updates["api_key_encrypted"], key) == _REFRESHED
    assert updates["api_key_encrypted"] != _REFRESHED
    assert updates["oauth_account_id"] == "acct-live"


@pytest.mark.usefixtures("owned_pool")
async def test_a_refresh_whose_token_write_fails_is_never_replayed(
    monkeypatch: pytest.MonkeyPatch, database: Database, clock: Clock
) -> None:
    # Given a stored login, the real token parser answering the refresh, and a token write that fails afterwards.
    existing = database.add(
        _model(refresh_token_encrypted=encrypt_data("oa-refresh-retained", get_settings().SECRET_KEY))
    )
    transport = FakeChatGPTTransport()
    monkeypatch.setattr(chatgpt_oauth, "_transport", transport)
    monkeypatch.setattr(handoff, "activate_pool_model_for_tenant", AsyncMock())

    async def update(**_changes: object) -> None:
        raise DbError("write down")

    monkeypatch.setattr(handoff.llm_model_dao, "update", update)

    # When the subscription refreshes, and the next caller then refreshes it too.
    with pytest.raises(DbError):
        _ = await handoff.refresh_subscription_model(existing)
    with pytest.raises(SubscriptionRefreshError) as again:
        _ = await handoff.refresh_subscription_model(existing)

    # Then the provider was asked once: the failed write left the claim on record (the two roll back together) and
    # over, so the second caller is told to sign in again instead of presenting the spent refresh token.
    assert len([call for call in transport.calls if call[2].get("grant_type") == "refresh_token"]) == 1
    assert again.value.terminal is True
    assert database.attempts[existing.id].lease_until <= clock.now
