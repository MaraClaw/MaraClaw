"""Whose request a refresh is: the caller's snapshot names a company, a provider and a login. A row that has since become
another company's or another provider's is never refreshed on that request, and a row whose login was replaced (by a
peer's refresh or a new sign-in) is the answer whatever its expiry, so an old claim never overwrites a newer login (both
providers; no network, no PostgreSQL)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from tests.test_enterprise_transaction_boundaries import owned_pool

from app.config import get_settings
from app.core.security import encrypt_data
from refresh_attempt_fakes import Database, FencedProvider, database, kit, provider
from subscription_renewal_fakes import FRESH, STALE, Kit, Move, clock, moved, stored_row

__all__ = ["clock", "database", "kit", "owned_pool", "provider"]

MOVES = ["company", "provider"]


@pytest.mark.parametrize("how", MOVES)
async def test_a_row_that_moved_since_the_snapshot_is_never_refreshed_on_the_old_request(
    kit: Kit, provider: FencedProvider, database: Database, how: Move
) -> None:
    # Given a caller's snapshot of a login, and a row that has since become another company's or another provider's.
    stale = stored_row(kit)
    _ = database.add(moved(stale, how))

    # When the snapshot is refreshed.
    with pytest.raises(HTTPException) as refused:
        _ = await kit.module.refresh_subscription_model(stale)

    # Then it is refused as a changed row: nothing was claimed and the provider was not asked.
    assert refused.value.status_code == 409
    assert database.attempts == {}
    assert provider.presented == []


@pytest.mark.parametrize(
    "expiry",
    [
        pytest.param(STALE - timedelta(days=1), id="shorter"),
        pytest.param(STALE, id="equal"),
        pytest.param(FRESH, id="later"),
    ],
)
async def test_a_snapshot_whose_login_was_replaced_gets_the_stored_row_whatever_its_expiry(
    kit: Kit, provider: FencedProvider, database: Database, expiry: datetime
) -> None:
    # Given a snapshot of a login and the stored row that replaced it (a peer's refresh or a new sign-in), whose expiry
    # is shorter than the snapshot's, the same, or later.
    stale = stored_row(kit)
    stored = database.add(
        replace(
            stale,
            api_key_encrypted="login-access",
            refresh_token_encrypted=encrypt_data("login-refresh", get_settings().SECRET_KEY),
            token_expires_at=expiry,
        )
    )

    # When the snapshot is refreshed.
    got = await kit.module.refresh_subscription_model(stale)

    # Then the stored row is the answer: the provider was not asked and nothing was claimed or written.
    assert got is stored
    assert provider.presented == []
    assert provider.writes == []
    assert database.attempts == {}


@pytest.mark.parametrize("how", MOVES)
async def test_an_engine_caller_keeps_its_own_row_when_that_row_moved_during_its_refresh(
    kit: Kit, provider: FencedProvider, database: Database, how: Move
) -> None:
    # Given an engine-side refresh (a guest start) that is at the provider.
    stale = database.add(stored_row(kit))
    provider.gate = asyncio.Event()
    guest = asyncio.create_task(kit.module.ensure_fresh_access_token(stale))
    await asyncio.wait_for(provider.entered.wait(), 2)

    # When the row becomes another company's or another provider's meanwhile, and the provider then answers.
    database.rows[stale.id] = moved(stale, how)
    provider.gate.set()
    got = await asyncio.wait_for(guest, 2)

    # Then the answer was written nowhere and the guest keeps the row it had, not the one that moved.
    assert provider.writes == []
    assert got is stale
