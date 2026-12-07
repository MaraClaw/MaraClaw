"""Real PostgreSQL: which subscription rows the renewal loop reads.

A row is a candidate when it is an enabled Grok or ChatGPT subscription of an active company and that company uses it
(a default or fallback slot, or the primary or fallback model of one of its agents). Opt in with
MARACLAW_TEST_POSTGRES_DSN; each test gets a unique schema built from the baseline, dropped afterwards.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from tests.test_company_model_slots_postgres import AgentSeed, SlotsDatabase, build_company, slots_db

from app.dao.llm_dao import llm_model_dao
from app.db.session import connection_ctx, transaction
from app.records.llm import SubscriptionRenewalCandidate

__all__ = ["slots_db"]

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
