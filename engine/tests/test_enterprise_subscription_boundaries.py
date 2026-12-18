import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from tests.test_enterprise_transaction_boundaries import _actor, _model, owned_pool
from tests.transaction_pool_fakes import CountingPool

__all__ = ["clock", "database", "kit", "owned_pool", "provider"]

from app.dao.llm_dao import llm_model_dao
from app.dao.user_dao import user_dao
from app.db import session
from app.records.llm import LLMModelRecord, RefreshFence
from app.services import enterprise_llm, grok_subscription, openclaw_hot_cache
from refresh_attempt_fakes import AUTHORITY_CHANGES, Database, FencedProvider, database, kit, provider
from subscription_renewal_fakes import Kit, clock, stored_row


async def test_activation_rollback_preserves_model_cache(monkeypatch, owned_pool):
    model = _model()
    cache_key = "bundle:enterprise-boundary-test"
    openclaw_hot_cache.cache_set(cache_key, "cached-model")
    monkeypatch.setattr(enterprise_llm.tenant_dao, "get", AsyncMock(return_value=None))

    async def activate_then_fail():
        async with session.connection_ctx():
            await enterprise_llm.activate_pool_model_for_tenant(model)
            raise RuntimeError("rollback")

    try:
        with pytest.raises(RuntimeError, match="rollback"):
            await activate_then_fail()
        assert openclaw_hot_cache.cache_get(cache_key) == "cached-model"
    finally:
        openclaw_hot_cache.cache_drop(cache_key)


@pytest.mark.parametrize("service", [grok_subscription])
@pytest.mark.parametrize("has_model", [False, True])
@pytest.mark.parametrize("outcome", ["revoked", "stale", "cancel", "failure", "success"])
async def test_device_poll_releases_pool_and_publishes_only_after_commit(
    monkeypatch, owned_pool, service, outcome, has_model
):
    model = _model()
    user = _actor(model)
    identity = user.identity
    assert identity is not None
    expires = datetime.now(UTC) + timedelta(minutes=10)
    common = {
        "session_id": "boundary-test",
        "tenant_id": model.tenant_id,
        "user_code": "CODE",
        "interval": 5,
        "expires_at": expires,
        "verification_url": "https://auth.invalid/device",
    }
    oauth_session = service.GrokOAuthSession(**common, device_code="device-secret")
    poll_name = "poll_device_token"
    status = service.grok_subscription_status
    monkeypatch.setattr(service, "_SESSIONS", {"boundary-test": oauth_session})
    snapshot = model if has_model else None
    current = SimpleNamespace(id="concurrent-model") if outcome == "stale" else snapshot
    monkeypatch.setattr(
        service.llm_model_dao, "get_subscription_for_tenant", AsyncMock(side_effect=[snapshot, current])
    )
    monkeypatch.setattr(service.llm_model_dao, "get", AsyncMock(return_value=model))
    fresh = replace(user, is_active=False) if outcome == "revoked" else user
    monkeypatch.setattr(user_dao, "get_with_identity", AsyncMock(return_value=fresh))

    async def remote(*args, **kwargs):
        assert session.get_connection() is None
        assert owned_pool.active == 0
        async with session.connection_ctx():
            pass
        if outcome == "cancel":
            raise asyncio.CancelledError
        if outcome == "failure":
            raise RuntimeError("provider unavailable")
        return SimpleNamespace(status="authorized", interval=5, tokens=SimpleNamespace())

    async def persist(*args, **kwargs):
        assert session.get_connection() is not None
        assert service._SESSIONS["boundary-test"].status == "pending"
        return model

    monkeypatch.setattr(service, poll_name, remote)
    save = AsyncMock(side_effect=persist)
    monkeypatch.setattr(service, "persist_subscription_tokens", save)
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await status(user, "boundary-test")
    elif outcome == "failure":
        with pytest.raises(RuntimeError, match="provider unavailable"):
            await status(user, "boundary-test")
    elif outcome in {"revoked", "stale"}:
        with pytest.raises(HTTPException) as exc:
            await status(user, "boundary-test")
        assert exc.value.status_code == (403 if outcome == "revoked" else 409)
    else:
        result = await status(user, "boundary-test")
        assert result.model_id == model.id
        assert service._SESSIONS["boundary-test"].status == "authorized"
    if outcome != "success":
        save.assert_not_awaited()
        assert service._SESSIONS["boundary-test"].status == "pending"
    assert owned_pool.active == 0


@pytest.mark.parametrize("service", [grok_subscription])
@pytest.mark.parametrize("outcome", ["revoked", "cancel", "failure", "success"])
async def test_device_start_releases_pool_and_rechecks_authority(monkeypatch, owned_pool, service, outcome):
    user = _actor(_model())
    monkeypatch.setattr(service, "_SESSIONS", {})
    fresh = replace(user, role="member") if outcome == "revoked" else user
    monkeypatch.setattr(user_dao, "get_with_identity", AsyncMock(return_value=fresh))

    async def remote():
        assert session.get_connection() is None
        assert owned_pool.active == 0
        async with session.connection_ctx():
            pass
        if outcome == "cancel":
            raise asyncio.CancelledError
        if outcome == "failure":
            raise RuntimeError("provider unavailable")
        return SimpleNamespace(
            device_code="private-device",
            device_auth_id="private-device",
            user_code="CODE",
            interval=5,
            verification_url="https://auth.invalid/device",
            expires_in=600,
        )

    monkeypatch.setattr(service, "request_device_code", remote)
    start = grok_subscription.start_grok_subscription_handoff
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await start(user, None)
    elif outcome == "failure":
        with pytest.raises(RuntimeError, match="provider unavailable"):
            await start(user, None)
    elif outcome == "revoked":
        with pytest.raises(HTTPException) as exc:
            await start(user, None)
        assert exc.value.status_code == 403
    else:
        result = await start(user, None)
        assert result.session_id in service._SESSIONS
    if outcome != "success":
        assert service._SESSIONS == {}
    assert owned_pool.active == 0


@pytest.mark.parametrize("change", AUTHORITY_CHANGES)
async def test_an_admin_whose_authority_is_gone_never_reaches_the_provider(
    kit: Kit, provider: FencedProvider, database: Database, change: str
) -> None:
    # Given an org admin refreshing a stale login after their authority changed.
    row = database.add(stored_row(kit))
    admin = provider.admin_for(row)
    provider.revoke(change)

    # When they refresh.
    with pytest.raises(HTTPException) as refused:
        _ = await kit.module.refresh_subscription_model(row, actor=admin)

    # Then the claim itself is refused under the fresh authority: no attempt was made and the provider was not asked.
    assert refused.value.status_code == 403
    assert provider.presented == []
    assert database.attempts == {}


async def test_an_admin_of_another_company_never_reaches_the_provider(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given an org admin of one company refreshing another company's login.
    row = database.add(stored_row(kit))
    foreign = provider.admin_for(replace(row, tenant_id=uuid4()))

    # When they refresh it.
    with pytest.raises(HTTPException) as refused:
        _ = await kit.module.refresh_subscription_model(row, actor=foreign)

    # Then they are refused before any attempt exists and before the provider is asked.
    assert refused.value.status_code == 403
    assert provider.presented == []
    assert database.attempts == {}


@pytest.fixture
def token_write(kit: Kit, database: Database, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The real token write of the kit's provider on the fake database: what it does to the row and the attempt, in order."""
    order: list[str] = []
    ended, superseded = database.end_refresh, database.supersede_refresh

    async def update(*, db_obj: LLMModelRecord, obj_in: dict[str, object]) -> LLMModelRecord:
        order.append("write")
        return replace(db_obj, **obj_in)

    async def end_refresh(fence: RefreshFence) -> bool:
        order.append("end")
        return await ended(fence)

    async def supersede_refresh(model_id: UUID) -> None:
        order.append("supersede")
        await superseded(model_id)

    monkeypatch.setattr(llm_model_dao, "update", update)
    monkeypatch.setattr(llm_model_dao, "end_refresh", end_refresh)
    monkeypatch.setattr(llm_model_dao, "supersede_refresh", supersede_refresh)
    monkeypatch.setattr(kit.module, "activate_pool_model_for_tenant", AsyncMock())
    return order


async def test_a_token_write_settles_the_claim_it_holds_in_the_transaction_of_the_write(
    kit: Kit, database: Database, owned_pool: CountingPool, token_write: list[str]
) -> None:
    # Given a stored login and the claim of the refresh that is writing it.
    row = database.add(stored_row(kit))
    claimed = await database.claim_refresh(row.id, timedelta(seconds=120))
    assert claimed.fence is not None

    # When the owner writes the refreshed tokens.
    saved = await kit.module.persist_subscription_tokens(
        row.tenant_id, kit.tokens("fresh-access"), existing=row, fence=claimed.fence
    )

    # Then the row is written first (it takes the row lock the claim took) and the claim ends after it, in the one
    # transaction that commits both.
    assert saved.id == row.id
    assert token_write == ["write", "end"]
    assert database.attempts == {}
    assert (owned_pool.raw.commits, owned_pool.raw.rollbacks) == (1, 0)


async def test_a_token_write_whose_claim_is_gone_is_refused_and_rolled_back(
    kit: Kit, database: Database, owned_pool: CountingPool, token_write: list[str]
) -> None:
    # Given a stored login and a claim that is no longer on record.
    row = database.add(stored_row(kit))
    lost = RefreshFence(row.id, uuid4())

    # When its former owner writes the refreshed tokens.
    with pytest.raises(HTTPException) as refused:
        _ = await kit.module.persist_subscription_tokens(
            row.tenant_id, kit.tokens("fresh-access"), existing=row, fence=lost
        )

    # Then the write is refused as a changed row and rolled back with the transaction.
    assert refused.value.status_code == 409
    assert token_write == ["write", "end"]
    assert (owned_pool.raw.commits, owned_pool.raw.rollbacks) == (0, 1)


async def test_a_new_sign_in_ends_the_unresolved_attempt_of_the_row_it_rewrites(
    kit: Kit, database: Database, owned_pool: CountingPool, token_write: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a stored login whose refresh was cut off after the provider may have spent its token.
    row = database.add(stored_row(kit))
    _ = database.peer_attempt(row, lease=-1)
    monkeypatch.setattr(llm_model_dao, "get_subscription_for_tenant", AsyncMock(return_value=row))

    # When an admin connects the login again.
    _ = await kit.module.persist_subscription_tokens(row.tenant_id, kit.tokens("login-access"))

    # Then the row is rewritten and the attempt ended in the same transaction, so a refresh can claim the row again.
    assert token_write == ["write", "supersede"]
    assert database.attempts == {}
    assert (owned_pool.raw.commits, owned_pool.raw.rollbacks) == (1, 0)
