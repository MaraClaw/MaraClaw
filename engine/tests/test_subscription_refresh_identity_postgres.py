"""Real PostgreSQL (opt in with MARACLAW_TEST_POSTGRES_DSN; each test gets a unique schema built from the baseline): the
refresh of a stored login as the claim row sees it. A login that replaced the caller's snapshot is the answer whatever
its expiry, a row that became another provider's is never refreshed on the old request, and an answer that may have
spent the refresh token leaves the real attempt unresolved, so the next caller is turned away without a provider call.
The renewal pass never presents the login a peer wrote after it listed the row, whatever that login's expiry."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import pytest
from fastapi import HTTPException
from tests.test_company_model_slots_postgres import SlotsDatabase, pushes, slots_db
from tests.test_subscription_refresh_failures import Transport, install, installed_transports
from tests.test_subscription_renewal_postgres import attempts, idp, stored, stored_login, subscribe

from app.core.json_types import JsonObject
from app.db.session import transaction
from app.services import subscription_renewal as renewal
from app.services.subscription_boundaries import SubscriptionRefreshError
from refresh_attempt_fakes import Provider, kit
from subscription_renewal_fakes import CHATGPT, FRESH, GROK, NOW, STALE, Clock, FakeRedis, Kit, clock, redis

__all__ = ["clock", "idp", "installed_transports", "kit", "pushes", "redis", "slots_db"]


async def expire_at(h: SlotsDatabase, model_id: UUID, expires: datetime | None) -> None:
    async with transaction(h.first):
        await h.first.execute(
            "UPDATE llm_models SET token_expires_at = %(expires)s WHERE id = %(id)s",
            {"id": model_id, "expires": expires},
        )


async def test_a_new_sign_in_that_expires_sooner_is_the_answer_for_a_snapshot_of_the_login_it_replaced(
    kit: Kit, slots_db: SlotsDatabase, idp: Provider, clock: Clock, pushes: list[str]
) -> None:
    # Given a stored login that is far from expiring, a caller's snapshot of it, and a new sign-in that replaced it with
    # a login that expires sooner.
    login = await stored_login(slots_db, kit, "replaced")
    await expire_at(slots_db, login.model_id, FRESH)
    snapshot = await stored(login.model_id)
    _ = await kit.module.persist_subscription_tokens(login.tenant_id, kit.tokens("login-access"))

    # When the snapshot is refreshed.
    got = await kit.module.refresh_subscription_model(snapshot)

    # Then the new sign-in is the answer: the provider was not asked and no attempt was made on it.
    assert got == await stored(login.model_id)
    assert idp.presented == []
    assert await attempts(slots_db) == {}


async def test_a_row_that_became_another_provider_is_never_refreshed_on_the_old_request(
    kit: Kit, slots_db: SlotsDatabase, idp: Provider, clock: Clock
) -> None:
    # Given a caller's snapshot of a login, and the row as another provider's login since.
    login = await stored_login(slots_db, kit, "moved")
    snapshot = await stored(login.model_id)
    other = CHATGPT if kit is GROK else GROK
    await subscribe(slots_db, login.model_id, other.auth_kind, access="other-access", refresh="other-refresh")

    # When the snapshot is refreshed.
    with pytest.raises(HTTPException) as refused:
        _ = await kit.module.refresh_subscription_model(snapshot)

    # Then it is refused as a changed row: the provider was not asked and no attempt was made.
    assert refused.value.status_code == 409
    assert idp.presented == []
    assert await attempts(slots_db) == {}


@pytest.mark.parametrize(
    ("status", "body"), [pytest.param(200, {}, id="success-without-tokens"), pytest.param(502, {}, id="bad-gateway")]
)
async def test_an_answer_that_may_have_spent_the_refresh_token_leaves_the_attempt_unresolved(
    kit: Kit, slots_db: SlotsDatabase, clock: Clock, status: int, body: JsonObject
) -> None:
    # Given a stored login and a token endpoint that answers its refresh without settling it.
    login = await stored_login(slots_db, kit, "ambiguous")
    snapshot = await stored(login.model_id)
    wire = Transport(status, body)
    install(kit, wire)

    # When the row is refreshed.
    with pytest.raises(SubscriptionRefreshError) as first:
        _ = await kit.module.refresh_subscription_model(snapshot)

    # Then its attempt stays on record with the lease run out, so nobody takes it over.
    held = await attempts(slots_db)
    assert set(held) == {login.model_id}
    assert held[login.model_id][1] is True

    # And the next caller is told to connect again and the token endpoint was asked once.
    with pytest.raises(SubscriptionRefreshError) as again:
        _ = await kit.module.refresh_subscription_model(snapshot)
    assert (first.value.terminal, again.value.terminal) == (False, True)
    assert len(wire.calls) == 1


@pytest.mark.parametrize("expiry", [pytest.param(STALE, id="the-listed-expiry"), pytest.param(None, id="no-expiry")])
async def test_a_login_a_peer_wrote_after_the_listing_is_not_presented_again_whatever_its_expiry(
    kit: Kit,
    slots_db: SlotsDatabase,
    idp: Provider,
    redis: FakeRedis,
    clock: Clock,
    pushes: list[str],
    expiry: datetime | None,
) -> None:
    # Given a stale login, and an admin who refreshes it after the pass listed it (while the pass looks up the block
    # flag) and whose new login expires exactly when the listed one did, or has no expiry like the listed one.
    login = await stored_login(slots_db, kit, "same-expiry")
    await expire_at(slots_db, login.model_id, expiry)

    async def admin_refreshes() -> None:
        _ = await kit.admin_refresh()(login.admin, login.model_id)
        await expire_at(slots_db, login.model_id, expiry)

    redis.meanwhile = admin_refreshes

    # When the pass runs.
    result = await renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW)

    # Then the admin's refresh was the only call to the provider: the pass counts the login renewed without presenting
    # the refresh token the admin was handed, the row is still the admin's write, and no attempt is left on record.
    assert idp.presented == ["old-refresh"]
    assert result == renewal.RenewalPass(renewed=1)
    assert (await stored(login.model_id)).token_expires_at == expiry
    assert await attempts(slots_db) == {}
