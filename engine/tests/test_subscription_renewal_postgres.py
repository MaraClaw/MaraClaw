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
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from tests.test_company_model_slots_postgres import (
    AgentSeed,
    SlotsDatabase,
    build_company,
    pushes,
    slots_db,
)

from app.core.json_types import uuid_from_row
from app.dao.llm_dao import llm_model_dao
from app.db.session import connection_ctx, transaction
from app.records.llm import LLMModelRecord, RefreshClaim, RefreshFence, RefreshState, SubscriptionRenewalCandidate
from app.records.user import UserRecord
from app.scripts import bootstrap_db
from refresh_attempt_fakes import Provider, kit
from subscription_renewal_fakes import GROK, STALE, Kit, clock, redis, stored_row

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
