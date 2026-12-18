"""Real PostgreSQL: which subscription rows the renewal loop reads, and who owns the refresh of one.

A row is a candidate when it is an enabled Grok or ChatGPT subscription of an active company and that company uses it
(a default or fallback slot, or the primary or fallback model of one of its agents).

The refresh of a row is owned by its attempt in ``llm_model_refresh_attempts``: the claim SQL (one winner, the lease, the
credential digest), the cascade with the model and the baseline rerun are proved on the tables, and so is what callers
racing on a row do with the real authority checks and token writes (one provider call, no replay of a spent token, a
stale result never written). Redis plays no part in any of it. Opt in with MARACLAW_TEST_POSTGRES_DSN; each test gets a
unique schema built from the baseline, dropped afterwards.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from redis.exceptions import RedisError
from tests.test_company_model_slots_postgres import (
    FAIL_AFTER_SECONDS,
    AgentSeed,
    SlotsDatabase,
    build_company,
    pushes,
    slots_db,
)

from app.config import get_settings
from app.core.json_types import uuid_from_row
from app.core.security import decrypt_data
from app.dao.llm_dao import llm_model_dao
from app.db.errors import DbError
from app.db.session import connection_ctx, transaction
from app.records.llm import LLMModelRecord, RefreshClaim, RefreshFence, RefreshState, SubscriptionRenewalCandidate
from app.records.user import UserRecord
from app.scripts import bootstrap_db
from app.services import subscription_renewal as renewal
from app.services.subscription_boundaries import SubscriptionRefreshError
from refresh_attempt_fakes import Provider, kit
from subscription_renewal_fakes import GROK, NOW, STALE, Clock, FakeRedis, Kit, clock, redis, stored_row

__all__ = ["clock", "kit", "pushes", "redis", "slots_db"]

EXPIRES = datetime(2030, 1, 1, tzinfo=UTC)
UPDATED = datetime(2029, 12, 31, tzinfo=UTC)


def marker(access: str) -> str:
    return hashlib.md5(access.encode(), usedforsecurity=False).hexdigest()


@dataclass(frozen=True, slots=True)
class Seeded:
    """The subscription rows by name; ``used`` are the ones the renewal loop must read."""

    ids: dict[str, UUID]
    used: frozenset[str]


async def subscribe(
    h: SlotsDatabase,
    model_id: UUID,
    kind: str,
    *,
    access: str,
    refresh: str | None,
    enabled: bool = True,
) -> None:
    async with transaction(h.first):
        await h.first.execute(
            "UPDATE llm_models SET auth_kind = %(kind)s, provider = 'grok', api_key_encrypted = %(access)s, "
            "refresh_token_encrypted = %(refresh)s, token_expires_at = %(expires)s, updated_at = %(updated)s, "
            "enabled = %(enabled)s WHERE id = %(id)s",
            {
                "id": model_id,
                "kind": kind,
                "access": access,
                "refresh": refresh,
                "expires": EXPIRES,
                "updated": UPDATED,
                "enabled": enabled,
            },
        )


async def seed(h: SlotsDatabase) -> Seeded:
    ids: dict[str, UUID] = {}
    grok, chatgpt = "grok_subscription", "chatgpt_subscription"

    # Company A: Grok is the company primary, ChatGPT only the fallback of one agent, and an API key is used as well.
    a = await build_company(
        h, "renew-a", primary="grok-a", fallback=None, seeds={"agent": AgentSeed(primary="keyed", fallback="gpt-a")}
    )
    await subscribe(h, a.models["grok-a"], grok, access="access-grok-a", refresh="refresh-a")
    await subscribe(h, a.models["gpt-a"], chatgpt, access="access-gpt-a", refresh=None)
    ids.update({"grok-a": a.models["grok-a"], "gpt-a": a.models["gpt-a"], "keyed": a.models["keyed"]})

    # Company B: a Grok login nobody uses.
    b = await build_company(h, "renew-b", primary=None, fallback=None, seeds={}, extra_models=("grok-b",))
    await subscribe(h, b.models["grok-b"], grok, access="access-grok-b", refresh="refresh-b")
    ids["grok-b"] = b.models["grok-b"]

    # Company C: a disabled company primary, and a ChatGPT login used as an agent's primary with an empty refresh token.
    c = await build_company(h, "renew-c", primary="grok-c", fallback=None, seeds={"agent": AgentSeed(primary="gpt-c")})
    await subscribe(h, c.models["grok-c"], grok, access="access-grok-c", refresh="refresh-c", enabled=False)
    await subscribe(h, c.models["gpt-c"], chatgpt, access="access-gpt-c", refresh="")
    ids.update({"grok-c": c.models["grok-c"], "gpt-c": c.models["gpt-c"]})

    # Company D: an inactive company that uses its Grok login.
    d = await build_company(h, "renew-d", primary="grok-d", fallback=None, seeds={})
    await subscribe(h, d.models["grok-d"], grok, access="access-grok-d", refresh="refresh-d")
    async with transaction(h.first):
        await h.first.execute("UPDATE tenants SET is_active = FALSE WHERE id = %(id)s", {"id": d.tenant_id})
    ids["grok-d"] = d.models["grok-d"]

    # Company E: its ChatGPT login is the company fallback.
    e = await build_company(h, "renew-e", primary="keyed-e", fallback="gpt-e", seeds={})
    await subscribe(h, e.models["gpt-e"], chatgpt, access="access-gpt-e", refresh="refresh-e")
    ids["gpt-e"] = e.models["gpt-e"]

    # A subscription row that belongs to no company.
    async with connection_ctx():
        orphan = await llm_model_dao.create(
            obj_in={
                "provider": "grok",
                "model": "grok-4.7",
                "api_key_encrypted": "access-orphan",
                "label": "orphan",
                "tenant_id": None,
                "auth_kind": grok,
                "refresh_token_encrypted": "refresh-orphan",
                "token_expires_at": EXPIRES,
            }
        )
    ids["orphan"] = orphan.id
    return Seeded(ids, frozenset({"grok-a", "gpt-a", "gpt-c", "gpt-e"}))


async def candidates() -> dict[UUID, SubscriptionRenewalCandidate]:
    return {row.id: row for row in await llm_model_dao.list_subscription_renewal_candidates()}


async def test_only_enabled_subscription_rows_an_active_company_uses_are_candidates(slots_db: SlotsDatabase) -> None:
    # Given used, unused, disabled, API-key, inactive-company and company-less rows.
    seeded = await seed(slots_db)

    # When the loop reads its candidates.
    found = await candidates()

    # Then exactly the used enabled subscription rows of active companies come back: referenced by a company slot (primary
    # or fallback) or by an agent (primary or fallback), and nothing else.
    assert set(found) == {seeded.ids[name] for name in seeded.used}


async def test_a_candidate_carries_what_the_pass_needs_and_no_credential(slots_db: SlotsDatabase) -> None:
    # Given the seeded company logins.
    seeded = await seed(slots_db)

    # When the loop reads its candidates.
    found = await candidates()

    # Then each carries its label, kind, expiry, last persist, whether a refresh token is stored (a NULL or empty one
    # is not) and a digest of the access token, whose change is how the loop sees a new login.
    grok = found[seeded.ids["grok-a"]]
    assert (grok.label, grok.auth_kind, grok.token_expires_at, grok.updated_at) == (
        "grok-a",
        "grok_subscription",
        EXPIRES,
        UPDATED,
    )
    assert grok.has_refresh_token is True
    assert grok.access_marker == marker("access-grok-a")
    assert found[seeded.ids["gpt-a"]].has_refresh_token is False
    assert found[seeded.ids["gpt-c"]].has_refresh_token is False
    assert found[seeded.ids["gpt-e"]].has_refresh_token is True
    assert {row.access_marker for row in found.values()} == {marker(f"access-{name}") for name in seeded.used}

    # And a login that is connected again has another marker.
    await subscribe(slots_db, seeded.ids["grok-a"], "grok_subscription", access="access-new", refresh="refresh-a")
    assert (await candidates())[seeded.ids["grok-a"]].access_marker == marker("access-new")


# --- who owns the refresh of a row ---

LEASE = timedelta(seconds=120)
# One literal statement per column: a stored credential edited without a sign-in.
EDIT_CREDENTIAL = {
    "api_key_encrypted": "UPDATE llm_models SET api_key_encrypted = 'edited' WHERE id = %(id)s",
    "refresh_token_encrypted": "UPDATE llm_models SET refresh_token_encrypted = 'edited' WHERE id = %(id)s",
}


@dataclass(frozen=True, slots=True)
class Login:
    """A company whose primary is a stale stored subscription login, and the signed-in org admin of that company."""

    model_id: UUID
    tenant_id: UUID
    admin: UserRecord


async def stored_login(h: SlotsDatabase, kit: Kit, slug: str) -> Login:
    """A company that uses a stale login of ``kit`` (refresh token ``old-refresh``), with an org admin."""
    company = await build_company(h, slug, primary="login", fallback=None, seeds={})
    model_id, identity_id, source = company.models["login"], uuid4(), stored_row(kit)
    async with transaction(h.first):
        await h.first.execute(
            "UPDATE llm_models SET auth_kind = %(kind)s, provider = %(provider)s, api_key_encrypted = %(access)s, "
            "refresh_token_encrypted = %(refresh)s, token_expires_at = %(expires)s, updated_at = %(expires)s "
            "WHERE id = %(id)s",
            {
                "id": model_id,
                "kind": source.auth_kind,
                "provider": source.provider,
                "access": source.api_key_encrypted,
                "refresh": source.refresh_token_encrypted,
                "expires": STALE,
            },
        )
        await h.first.execute(
            "INSERT INTO identities (id, email) VALUES (%(id)s, %(email)s)",
            {"id": identity_id, "email": f"{slug}@example.test"},
        )
        await h.first.execute(
            "UPDATE users SET identity_id = %(identity)s WHERE id = %(id)s",
            {"identity": identity_id, "id": company.admin.id},
        )
    return Login(model_id, company.tenant_id, replace(company.admin, identity_id=identity_id))


async def stored(model_id: UUID) -> LLMModelRecord:
    row = await llm_model_dao.get(model_id)
    assert row is not None
    return row


async def attempts(h: SlotsDatabase) -> dict[UUID, tuple[UUID, bool]]:
    """Every refresh attempt on record: its claim token and whether its lease has run out."""
    async with transaction(h.first):
        rows = await h.first.fetchall(
            "SELECT model_id, claim_token, lease_expires_at <= clock_timestamp() AS lapsed "
            "FROM llm_model_refresh_attempts"
        )
    return {uuid_from_row(row["model_id"]): (uuid_from_row(row["claim_token"]), bool(row["lapsed"])) for row in rows}


async def claim(model_id: UUID) -> RefreshClaim:
    return await llm_model_dao.claim_refresh(model_id, LEASE)


def fence_of(claimed: RefreshClaim) -> RefreshFence:
    assert claimed.state is RefreshState.CLAIMED
    assert claimed.fence is not None
    return claimed.fence


@pytest.fixture
def idp(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> Provider:
    """The identity provider every refresh calls; the authority checks and token writes behind it are the real ones."""
    fake = Provider(kit)
    fake.install(monkeypatch)
    return fake


async def test_of_eight_racing_claims_exactly_one_wins_and_the_rest_find_it_live(slots_db: SlotsDatabase) -> None:
    # Given a stored login and eight callers about to claim its refresh at once.
    login = await stored_login(slots_db, GROK, "claim-race")

    # When they all claim.
    claims = await asyncio.gather(*(claim(login.model_id) for _ in range(8)))

    # Then one is the owner, the other seven find its attempt live, and the owner's token is the only one on record.
    owners = [fence_of(claimed) for claimed in claims if claimed.state is RefreshState.CLAIMED]
    assert len(owners) == 1
    assert [(claimed.state, claimed.fence) for claimed in claims if claimed.fence is None] == [
        (RefreshState.LIVE, None)
    ] * 7
    assert await attempts(slots_db) == {login.model_id: (owners[0].token, False)}
    assert await llm_model_dao.refresh_in_flight(login.model_id) is True


async def test_an_abandoned_or_lapsed_claim_is_unresolved_and_nobody_takes_it_over(slots_db: SlotsDatabase) -> None:
    # Given one claim whose owner marked it unresolved, and one whose lease ran out with its owner gone.
    abandoned = await stored_login(slots_db, GROK, "abandoned")
    lapsed = await stored_login(slots_db, GROK, "lapsed")
    gave_up = fence_of(await claim(abandoned.model_id))
    crashed = fence_of(await claim(lapsed.model_id))
    await llm_model_dao.abandon_refresh(gave_up)
    async with transaction(slots_db.first):
        await slots_db.first.execute(
            "UPDATE llm_model_refresh_attempts SET lease_expires_at = clock_timestamp() - interval '1 second' "
            "WHERE model_id = %(id)s",
            {"id": lapsed.model_id},
        )

    # When the next caller of each claims.
    after_abandon = await claim(abandoned.model_id)
    after_lapse = await claim(lapsed.model_id)

    # Then neither is in flight, both are unresolved with no claim handed out, and the owners' tokens stay on record.
    assert [(after.state, after.fence) for after in (after_abandon, after_lapse)] == [
        (RefreshState.UNRESOLVED, None)
    ] * 2
    assert not await llm_model_dao.refresh_in_flight(abandoned.model_id)
    assert not await llm_model_dao.refresh_in_flight(lapsed.model_id)
    assert await attempts(slots_db) == {
        abandoned.model_id: (gave_up.token, True),
        lapsed.model_id: (crashed.token, True),
    }


async def test_only_the_owner_ends_a_claim_and_an_ended_claim_can_be_taken_again(slots_db: SlotsDatabase) -> None:
    # Given a claimed refresh and a caller that does not own it.
    login = await stored_login(slots_db, GROK, "owner")
    owner = fence_of(await claim(login.model_id))
    stranger = RefreshFence(login.model_id, uuid4())

    # When the stranger ends and abandons it.
    ended = await llm_model_dao.end_refresh(stranger)
    await llm_model_dao.abandon_refresh(stranger)

    # Then the claim is untouched and live.
    assert ended is False
    assert await attempts(slots_db) == {login.model_id: (owner.token, False)}

    # And when the owner ends it, once, the next caller takes the row with a claim of its own.
    assert await llm_model_dao.end_refresh(owner) is True
    assert await llm_model_dao.end_refresh(owner) is False
    assert await attempts(slots_db) == {}
    assert fence_of(await claim(login.model_id)).token != owner.token


@pytest.mark.parametrize("column", sorted(EDIT_CREDENTIAL))
async def test_a_changed_credential_supersedes_a_claim_made_on_the_old_one(
    slots_db: SlotsDatabase, column: str
) -> None:
    # Given a live claim on a login.
    login = await stored_login(slots_db, GROK, "digest")
    old = fence_of(await claim(login.model_id))

    # When the stored credential changes without going through the claim (a new sign-in or an edit of the row).
    async with transaction(slots_db.first):
        await slots_db.first.execute(EDIT_CREDENTIAL[column], {"id": login.model_id})

    # Then the old claim no longer counts as in flight, the next caller takes the row over instead of being refused,
    # and the old owner cannot end the claim that replaced its own.
    assert await llm_model_dao.refresh_in_flight(login.model_id) is False
    new = fence_of(await claim(login.model_id))
    assert new.token != old.token
    assert await llm_model_dao.end_refresh(old) is False
    assert await attempts(slots_db) == {login.model_id: (new.token, False)}


async def test_an_attempt_leaves_with_its_model_and_only_with_it(slots_db: SlotsDatabase) -> None:
    # Given two companies, each with a claimed refresh.
    gone = await stored_login(slots_db, GROK, "gone")
    kept = await stored_login(slots_db, GROK, "kept")
    _ = fence_of(await claim(gone.model_id))
    survivor = fence_of(await claim(kept.model_id))

    # When the first model is deleted.
    async with transaction(slots_db.first):
        await slots_db.first.execute("DELETE FROM llm_models WHERE id = %(id)s", {"id": gone.model_id})

    # Then its attempt is gone with it and the other company's claim is untouched.
    assert await attempts(slots_db) == {kept.model_id: (survivor.token, False)}


async def test_a_baseline_rerun_keeps_the_attempts_and_their_rules(slots_db: SlotsDatabase) -> None:
    # Given a claimed refresh.
    login = await stored_login(slots_db, GROK, "rerun")
    owner = fence_of(await claim(login.model_id))

    # When the baseline is applied again, as every engine start does.
    async with transaction(slots_db.first):
        for statement in bootstrap_db._statement_bodies(bootstrap_db.SCHEMA_BASELINE.read_text()):
            await slots_db.first.execute(statement)

    # Then the attempt is as it was, and the table still has its key and its cascade from the model.
    assert await attempts(slots_db) == {login.model_id: (owner.token, False)}
    async with transaction(slots_db.first):
        rules = await slots_db.first.fetchone(
            "SELECT count(*) FILTER (WHERE contype = 'p') AS keys, "
            "count(*) FILTER (WHERE contype = 'f' AND confdeltype = 'c' AND confrelid = 'llm_models'::regclass) "
            "AS cascades FROM pg_constraint WHERE conrelid = 'llm_model_refresh_attempts'::regclass"
        )
    assert rules is not None
    assert (rules["keys"], rules["cascades"]) == (1, 1)


async def test_an_admin_refresh_and_the_renewal_loop_make_one_provider_call(
    kit: Kit, slots_db: SlotsDatabase, idp: Provider, clock: Clock, pushes: list[str]
) -> None:
    # Given a stale company login, and the renewal loop and an admin both about to refresh it.
    login = await stored_login(slots_db, kit, "race")
    due = (await candidates())[login.model_id]
    idp.gate = asyncio.Event()

    # When the loop is at the provider, the admin refreshes meanwhile, and then the provider answers.
    loop = asyncio.create_task(renewal._renew(due, NOW))
    async with asyncio.timeout(FAIL_AFTER_SECONDS):
        await idp.entered.wait()
        admin = asyncio.create_task(kit.admin_refresh()(login.admin, login.model_id))
        await clock.waiting.wait()
        idp.gate.set()
        outcome, _answer = await asyncio.gather(loop, admin)

    # Then the provider was asked once, the answer is the one stored write, and the attempt is settled.
    assert idp.presented == ["old-refresh"]
    assert outcome == "renewed"
    refreshed = await stored(login.model_id)
    assert refreshed.token_expires_at is not None
    assert refreshed.token_expires_at > STALE
    assert decrypt_data(refreshed.api_key_encrypted, get_settings().SECRET_KEY) == "fresh-access"
    assert await attempts(slots_db) == {}


async def test_a_provider_answer_whose_write_fails_is_never_replayed_until_a_new_sign_in(
    kit: Kit,
    slots_db: SlotsDatabase,
    idp: Provider,
    clock: Clock,
    pushes: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a stale login, a provider that answers, and a token write that fails afterwards.
    login = await stored_login(slots_db, kit, "write-fails")
    snapshot = await stored(login.model_id)

    async def failing(*, db_obj: LLMModelRecord, obj_in: Mapping[str, object]) -> LLMModelRecord:
        raise DbError("write down")

    # When the row is refreshed.
    with monkeypatch.context() as patch:
        patch.setattr(llm_model_dao, "update", failing)
        with pytest.raises(DbError):
            _ = await kit.module.refresh_subscription_model(snapshot)

    # Then the stored login is untouched and its attempt stays on record, over.
    assert await stored(login.model_id) == snapshot
    held = await attempts(slots_db)
    assert set(held) == {login.model_id}
    assert held[login.model_id][1] is True

    # And the spent refresh token is not replayed: the next caller is told to sign in again, the provider is not asked.
    with pytest.raises(SubscriptionRefreshError) as again:
        _ = await kit.module.refresh_subscription_model(snapshot)
    assert again.value.terminal is True
    assert idp.presented == ["old-refresh"]

    # And a new sign-in ends the attempt, so the row refreshes again, on the refresh token of that sign-in.
    signed_in = await kit.module.persist_subscription_tokens(login.tenant_id, kit.tokens("login-access"))
    assert await attempts(slots_db) == {}
    _ = await kit.module.refresh_subscription_model(signed_in)
    assert idp.presented == ["old-refresh", "rotated"]


@pytest.mark.parametrize("change", ["a-new-sign-in", "a-delete"])
async def test_a_refresh_that_lost_its_row_writes_nothing_and_guests_keep_the_committed_login(
    kit: Kit, slots_db: SlotsDatabase, idp: Provider, clock: Clock, pushes: list[str], change: str
) -> None:
    # Given an engine-side refresh (a guest start) that is at the provider.
    login = await stored_login(slots_db, kit, "lost-row")
    snapshot = await stored(login.model_id)
    idp.gate = asyncio.Event()
    guest = asyncio.create_task(kit.module.ensure_fresh_access_token(snapshot))
    async with asyncio.timeout(FAIL_AFTER_SECONDS):
        await idp.entered.wait()

    # When an admin connects the login again, or deletes it, before the provider answers.
    if change == "a-new-sign-in":
        _ = await kit.module.persist_subscription_tokens(login.tenant_id, kit.tokens("login-access"))
    else:
        async with transaction(slots_db.first):
            await slots_db.first.execute("DELETE FROM llm_models WHERE id = %(id)s", {"id": login.model_id})
    idp.gate.set()
    async with asyncio.timeout(FAIL_AFTER_SECONDS):
        got = await guest

    # Then the provider's answer reached no row: the guest holds the committed login (the snapshot when the row is
    # gone), and no attempt is left behind.
    assert idp.presented == ["old-refresh"]
    assert await attempts(slots_db) == {}
    if change == "a-new-sign-in":
        committed = await stored(login.model_id)
        assert got == committed
        assert decrypt_data(committed.api_key_encrypted, get_settings().SECRET_KEY) == "login-access"
    else:
        assert got == snapshot


async def test_an_unresolved_attempt_holds_up_no_other_company(
    kit: Kit, slots_db: SlotsDatabase, idp: Provider, clock: Clock, pushes: list[str]
) -> None:
    # Given one company whose refresh was cut off after the provider may have spent its token, and another with a
    # stale login.
    stuck = await stored_login(slots_db, kit, "stuck")
    other = await stored_login(slots_db, kit, "other")
    cut_off = fence_of(await claim(stuck.model_id))
    await llm_model_dao.abandon_refresh(cut_off)
    stuck_row, other_row = await stored(stuck.model_id), await stored(other.model_id)

    # When both are refreshed at once.
    refused, refreshed = await asyncio.gather(
        kit.module.refresh_subscription_model(stuck_row),
        kit.module.refresh_subscription_model(other_row),
        return_exceptions=True,
    )

    # Then the first is told to sign in again without the provider being asked, and the second refreshed on its own.
    assert isinstance(refused, SubscriptionRefreshError)
    assert refused.terminal is True
    assert isinstance(refreshed, LLMModelRecord)
    assert refreshed.id == other.model_id
    assert idp.presented == ["old-refresh"]
    assert await attempts(slots_db) == {stuck.model_id: (cut_off.token, True)}


async def test_a_revoked_admin_is_refused_before_the_provider_is_asked(
    kit: Kit, slots_db: SlotsDatabase, idp: Provider, clock: Clock
) -> None:
    # Given an org admin whose identity was deactivated, and a stale login of their company.
    login = await stored_login(slots_db, kit, "revoked")
    snapshot = await stored(login.model_id)
    async with transaction(slots_db.first):
        await slots_db.first.execute(
            "UPDATE identities SET is_active = FALSE WHERE id = %(id)s", {"id": login.admin.identity_id}
        )

    # When they refresh it.
    with pytest.raises(HTTPException) as refused:
        _ = await kit.module.refresh_subscription_model(snapshot, actor=login.admin)

    # Then the claim itself is refused under the fresh authority: no attempt was made and the provider was not asked.
    assert refused.value.status_code == 403
    assert idp.presented == []
    assert await attempts(slots_db) == {}


async def test_the_renewal_pass_contends_with_a_live_admin_refresh_after_redis_is_lost(
    kit: Kit, slots_db: SlotsDatabase, idp: Provider, redis: FakeRedis, clock: Clock, pushes: list[str]
) -> None:
    # Given a stale company login that an admin is refreshing (their provider call is open), and a Redis that is lost
    # right after the pass looked up the block flag.
    login = await stored_login(slots_db, kit, "pass-vs-admin")
    idp.gate = asyncio.Event()
    admin = asyncio.create_task(kit.admin_refresh()(login.admin, login.model_id))
    redis.lost_after_get = RedisError("gone")

    # When the public pass reaches the login while the admin is at the provider, waits for them, and their call answers.
    async with asyncio.timeout(FAIL_AFTER_SECONDS):
        await idp.entered.wait()
        sweep = asyncio.create_task(renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW))
        await clock.waiting.wait()
        idp.gate.set()
        result, _ = await asyncio.gather(sweep, admin)

    # Then the provider was asked once, the pass counts the login renewed, Redis was asked the flag and nothing else, and
    # the stored login is the admin's write with its attempt settled.
    assert idp.presented == ["old-refresh"]
    assert result == renewal.RenewalPass(renewed=1)
    assert redis.commands == ["get"]
    refreshed = await stored(login.model_id)
    assert decrypt_data(refreshed.api_key_encrypted, get_settings().SECRET_KEY) == "fresh-access"
    assert await attempts(slots_db) == {}


async def test_a_login_an_admin_refreshed_after_the_listing_is_not_refreshed_again(
    kit: Kit, slots_db: SlotsDatabase, idp: Provider, redis: FakeRedis, clock: Clock, pushes: list[str]
) -> None:
    # Given a stale company login, and an admin who refreshes it while the pass looks up the block flag, after the pass
    # listed it as due.
    login = await stored_login(slots_db, kit, "stale-listing")
    written: list[LLMModelRecord] = []

    async def admin_refreshes() -> None:
        _ = await kit.admin_refresh()(login.admin, login.model_id)
        written.append(await stored(login.model_id))

    redis.meanwhile = admin_refreshes

    # When the public pass runs.
    result = await renewal.run_renewal_pass(renewal.RenewalMemory(), clock=lambda: NOW)

    # Then the admin's refresh was the only call to the provider and the only write: the pass counts the login renewed
    # without presenting the new refresh token or writing the row again.
    assert idp.presented == ["old-refresh"]
    assert result == renewal.RenewalPass(renewed=1)
    assert await stored(login.model_id) == written[0]
    assert await attempts(slots_db) == {}
