"""Tenant row cache and IM token cache."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import asdict
from uuid import uuid4

import httpx
import pytest
from tests.im_webhook_fixtures import channel_config
from tests.test_redis_cache import FakeRedis

from app.api import teams
from app.core import redis_cache, tenant_cache
from app.core.row_memo import clear_row_memo
from app.dao.tenant_dao import tenant_dao
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.services import im_token_cache
from app.services.channels import google_chat
from im_token_cache_fakes import GoogleWire, TeamsWire, private_key_pem, service_account


@pytest.fixture
def fake_cache(monkeypatch: pytest.MonkeyPatch):
    redis_cache.reset_circuit()
    clear_row_memo()
    client = FakeRedis()

    async def get_cache_redis() -> FakeRedis:
        return client

    monkeypatch.setattr(redis_cache, "_client", get_cache_redis)
    monkeypatch.setattr(tenant_cache, "_ttl", lambda: 60)
    monkeypatch.setattr(im_token_cache, "_ttl_enabled", lambda: True)
    yield client
    redis_cache.reset_circuit()
    clear_row_memo()


def _tenant() -> TenantRecord:
    return TenantRecord(
        id=uuid4(),
        name="Acme",
        slug="acme",
        timezone="Asia/Shanghai",
        a2a_async_enabled=True,
        is_active=True,
        tier=OrganizationPlanId.PRO,
    )


@pytest.mark.asyncio
async def test_tenant_cache_roundtrip(fake_cache: FakeRedis) -> None:
    tenant = _tenant()
    await tenant_cache.set_cached_tenant(tenant, observed_ver=await tenant_cache.peek_tenant_version(tenant.id))
    loaded = await tenant_cache.get_cached_tenant(tenant.id)
    assert loaded is not None
    assert loaded.slug == "acme"
    assert loaded.timezone == "Asia/Shanghai"
    assert loaded.a2a_async_enabled is True


@pytest.mark.asyncio
async def test_tenant_cache_bump_invalidates(fake_cache: FakeRedis) -> None:
    tenant = _tenant()
    await tenant_cache.set_cached_tenant(tenant, observed_ver=await tenant_cache.peek_tenant_version(tenant.id))
    await tenant_cache.bump_tenant_cache(tenant.id)
    assert await tenant_cache.get_cached_tenant(tenant.id) is None


async def test_tenant_misses_when_only_generation_read_fails(fake_cache: FakeRedis) -> None:
    tenant = _tenant()
    fake_cache.store[tenant_cache._ver_key(tenant.id)] = "0"
    await tenant_cache.set_cached_tenant(tenant, observed_ver=await tenant_cache.peek_tenant_version(tenant.id))
    fake_cache.fail_gets.add(tenant_cache._ver_key(tenant.id))

    loaded = await tenant_cache.get_cached_tenant(tenant.id)

    assert loaded is None


@pytest.mark.parametrize("recreate", [False, True])
async def test_expired_generation_cannot_revalidate_old_tenant(fake_cache: FakeRedis, recreate: bool) -> None:
    tenant = _tenant()
    key = tenant_cache._ver_key(tenant.id)
    await redis_cache.bump_version(key)
    await tenant_cache.set_cached_tenant(tenant, observed_ver=await tenant_cache.peek_tenant_version(tenant.id))
    fake_cache.store.pop(key)

    if recreate:
        await redis_cache.bump_version(key)
    loaded = await tenant_cache.get_cached_tenant(tenant.id)

    assert loaded is None


@pytest.mark.parametrize("after_observation", [False, True])
async def test_tenant_fill_requires_successful_generation_observations(
    fake_cache: FakeRedis, after_observation: bool
) -> None:
    tenant = _tenant()
    observed = await tenant_cache.peek_tenant_version(tenant.id) if after_observation else None
    fake_cache.fail_gets.add(tenant_cache._ver_key(tenant.id))
    if not after_observation:
        observed = await tenant_cache.peek_tenant_version(tenant.id)
        fake_cache.fail_gets.clear()
        redis_cache.reset_circuit()

    await tenant_cache.set_cached_tenant(tenant, observed_ver=observed)

    assert tenant_cache._row_key(tenant.id) not in fake_cache.store


async def test_tenant_fill_refuses_missing_current_generation(fake_cache: FakeRedis) -> None:
    tenant = _tenant()
    observed = await tenant_cache.peek_tenant_version(tenant.id)
    fake_cache.store.pop(tenant_cache._ver_key(tenant.id))

    await tenant_cache.set_cached_tenant(tenant, observed_ver=observed)

    assert tenant_cache._row_key(tenant.id) not in fake_cache.store


class _TenantTable:
    """The one ``tenants`` row behind a fake checkout: the toggle's UPDATE writes it, every statement reads it back."""

    def __init__(self, tenant: TenantRecord) -> None:
        self.row: dict[str, object] = asdict(tenant)
        self.statements: list[tuple[str, dict[str, object]]] = []

    async def fetchone(self, query: str, params: dict[str, object]) -> dict[str, object]:
        self.statements.append((" ".join(query.split()), params))
        if "boards_enabled" in params:
            self.row["boards_enabled"] = params["boards_enabled"]
        return dict(self.row)


async def test_boards_toggle_writes_the_flag_and_replaces_the_snapshot_it_made_stale(
    fake_cache: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a warm snapshot of an organization that has the feature off.
    tenant = _tenant()
    table = _TenantTable(tenant)

    @asynccontextmanager
    async def session() -> AsyncGenerator[_TenantTable]:
        yield table

    monkeypatch.setattr(tenant_dao, "session", session)
    await tenant_cache.set_cached_tenant(tenant, observed_ver=await tenant_cache.peek_tenant_version(tenant.id))
    warm = await tenant_cache.get_cached_tenant(tenant.id)
    assert warm is not None
    assert warm.boards_enabled is False

    # When the platform admin turns it on.
    updated = await tenant_dao.set_boards_enabled(tenant, True)

    # Then one UPDATE wrote the column and the warm snapshot no longer answers.
    assert updated.boards_enabled is True
    ((statement, params),) = table.statements
    assert statement.startswith("UPDATE tenants SET boards_enabled = %(boards_enabled)s WHERE id = %(id)s RETURNING ")
    assert params == {"id": tenant.id, "boards_enabled": True}
    assert await tenant_cache.get_cached_tenant(tenant.id) is None

    # And the next read through the DAO fills a snapshot that carries the new value.
    clear_row_memo()
    reloaded = await tenant_dao.get(tenant.id)
    assert reloaded is not None
    assert reloaded.boards_enabled is True
    refilled = await tenant_cache.get_cached_tenant(tenant.id)
    assert refilled is not None
    assert refilled.boards_enabled is True


@pytest.mark.asyncio
async def test_im_token_cache_roundtrip(fake_cache: FakeRedis) -> None:
    await im_token_cache.set_cached_im_token("feishu", "cli_abc", "tok-1", ttl=600, secret="sec")
    assert await im_token_cache.get_cached_im_token("feishu", "cli_abc", secret="sec") == "tok-1"
    stored = " ".join(fake_cache.store.keys())
    assert "cli_abc" not in stored
    assert "sec" not in stored
    await im_token_cache.drop_cached_im_token("feishu", "cli_abc", secret="sec")
    assert await im_token_cache.get_cached_im_token("feishu", "cli_abc", secret="sec") is None


@pytest.mark.asyncio
async def test_im_token_cache_isolates_secrets(fake_cache: FakeRedis) -> None:
    await im_token_cache.set_cached_im_token("wecom", "corp1", "tok-a", ttl=600, secret="secret-a")
    await im_token_cache.set_cached_im_token("wecom", "corp1", "tok-b", ttl=600, secret="secret-b")
    assert await im_token_cache.get_cached_im_token("wecom", "corp1", secret="secret-a") == "tok-a"
    assert await im_token_cache.get_cached_im_token("wecom", "corp1", secret="secret-b") == "tok-b"


class Mint:
    """A token mint over a MockTransport that parks every request until `gate` opens."""

    def __init__(self) -> None:
        self.calls: int = 0
        self.status: int = 200
        self.gate: asyncio.Event = asyncio.Event()
        self.started: asyncio.Event = asyncio.Event()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        self.started.set()
        await self.gate.wait()
        return httpx.Response(self.status, json={"token": f"tok-{self.calls}"})

    async def __call__(self) -> im_token_cache.MintedToken:
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handle)) as client:
            response = await client.get("https://idp.test/token")
        if response.is_error:
            raise im_token_cache.ImTokenRefusedError(response)
        return im_token_cache.MintedToken(str(response.json()["token"]), 7200)


KEY = im_token_cache.ImTokenKey("wecom", "corp1", "secret-a")
STORED = ("wecom", "corp1", "secret-a")


async def test_concurrent_misses_share_one_mint_per_key(fake_cache: FakeRedis) -> None:
    mint = Mint()
    callers = [asyncio.create_task(im_token_cache.get_or_mint_im_token(KEY, mint)) for _ in range(5)]
    async with asyncio.timeout(5):
        await mint.started.wait()
    mint.gate.set()

    assert await asyncio.gather(*callers) == ["tok-1"] * 5
    assert mint.calls == 1
    assert await im_token_cache.get_cached_im_token(*STORED[:2], secret=STORED[2]) == "tok-1"
    assert await im_token_cache.get_or_mint_im_token(KEY, mint) == "tok-1"
    assert mint.calls == 1
    other = im_token_cache.ImTokenKey("wecom", "corp1", "secret-b")
    assert await im_token_cache.get_or_mint_im_token(other, mint) == "tok-2"


async def test_cancelled_leader_leaves_the_mint_running_for_waiters(fake_cache: FakeRedis) -> None:
    mint = Mint()
    leader = asyncio.create_task(im_token_cache.get_or_mint_im_token(KEY, mint))
    waiters = [asyncio.create_task(im_token_cache.get_or_mint_im_token(KEY, mint)) for _ in range(2)]
    async with asyncio.timeout(5):
        await mint.started.wait()
    _ = leader.cancel()
    mint.gate.set()

    assert await asyncio.gather(*waiters) == ["tok-1"] * 2
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert mint.calls == 1
    assert await im_token_cache.get_cached_im_token(*STORED[:2], secret=STORED[2]) == "tok-1"


async def test_failed_mint_reaches_waiters_and_is_never_cached(fake_cache: FakeRedis) -> None:
    mint = Mint()
    mint.status = 503
    callers = [asyncio.create_task(im_token_cache.get_or_mint_im_token(KEY, mint)) for _ in range(3)]
    async with asyncio.timeout(5):
        await mint.started.wait()
    mint.gate.set()

    failures = await asyncio.gather(*callers, return_exceptions=True)
    assert all(isinstance(failure, im_token_cache.ImTokenRefusedError) for failure in failures)
    assert failures[0] is failures[1] is failures[2]
    assert mint.calls == 1
    assert fake_cache.store == {}
    mint.status = 200
    assert await im_token_cache.get_or_mint_im_token(KEY, mint) == "tok-2"


async def test_empty_mint_is_returned_but_not_cached(fake_cache: FakeRedis) -> None:
    async def empty() -> im_token_cache.MintedToken:
        return im_token_cache.MintedToken("")

    assert await im_token_cache.get_or_mint_im_token(KEY, empty) == ""
    assert fake_cache.store == {}


async def test_redis_outage_falls_open_to_a_direct_mint(fake_cache: FakeRedis) -> None:
    mint = Mint()
    mint.gate.set()
    fake_cache.fail = True

    assert await im_token_cache.get_or_mint_im_token(KEY, mint) == "tok-1"
    assert mint.calls == 1


async def test_rejection_drop_only_removes_the_rejected_token(
    fake_cache: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def compare_and_delete(script: str, numkeys: int, key: str, expected: str) -> int:
        if fake_cache.fail:
            raise RuntimeError("redis down")
        return int(fake_cache.store.get(key) == expected and fake_cache.store.pop(key) is not None)

    monkeypatch.setattr(fake_cache, "eval", compare_and_delete, raising=False)
    await im_token_cache.set_cached_im_token(*STORED[:2], "fresh", ttl=600, secret=STORED[2])

    await im_token_cache.drop_rejected_im_token(KEY, "stale")
    assert await im_token_cache.get_cached_im_token(*STORED[:2], secret=STORED[2]) == "fresh"
    fake_cache.fail = True
    await im_token_cache.drop_rejected_im_token(KEY, "fresh")
    fake_cache.fail = False
    assert await im_token_cache.get_cached_im_token(*STORED[:2], secret=STORED[2]) == "fresh"
    await im_token_cache.drop_rejected_im_token(KEY, "fresh")
    assert await im_token_cache.get_cached_im_token(*STORED[:2], secret=STORED[2]) is None


@pytest.mark.asyncio
async def test_tenant_cache_set_skips_after_bump(fake_cache: FakeRedis) -> None:
    tenant = _tenant()
    observed = await tenant_cache.peek_tenant_version(tenant.id)
    await tenant_cache.bump_tenant_cache(tenant.id)
    await tenant_cache.set_cached_tenant(tenant, observed_ver=observed)
    assert await tenant_cache.get_cached_tenant(tenant.id) is None


SCOPE = google_chat.CHAT_BOT_SCOPE


async def test_google_chat_token_is_stored_under_a_hashed_key_for_the_reported_lifetime(
    fake_cache: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = GoogleWire()
    wire.install(monkeypatch)
    account = service_account()

    assert await google_chat._service_account_access_token(account, [SCOPE]) == "token-1"

    ((key, value),) = fake_cache.store.items()
    assert value == "token-1"
    assert fake_cache.expires[key] == 3300
    assert "bot@proj" not in key
    assert private_key_pem(0) not in key
    # A later caller, in this or another process, finds it without a second exchange.
    assert await google_chat._service_account_access_token(account, [SCOPE]) == "token-1"
    assert wire.exchanges == 1
    # A rotated key is a different entry.
    assert await google_chat._service_account_access_token(service_account(key=1), [SCOPE]) == "token-2"
    assert len(fake_cache.store) == 2


async def test_a_refused_google_chat_mint_reaches_every_waiting_caller_and_is_never_stored(
    fake_cache: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = GoogleWire()
    wire.install(monkeypatch)
    wire.token_status = 400
    wire.token_gate.clear()
    callers = [
        asyncio.create_task(google_chat._service_account_access_token(service_account(), [SCOPE])) for _ in range(3)
    ]
    async with asyncio.timeout(5):
        await wire.token_started.wait()
    wire.token_gate.set()

    outcomes = await asyncio.gather(*callers, return_exceptions=True)

    assert [type(outcome) for outcome in outcomes] == [ValueError] * 3
    assert wire.exchanges == 1
    assert fake_cache.store == {}
    wire.token_status = 200
    assert await google_chat._service_account_access_token(service_account(), [SCOPE]) == "token-2"


async def test_a_redis_outage_falls_open_to_a_direct_google_chat_mint(
    fake_cache: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = GoogleWire()
    wire.install(monkeypatch)
    fake_cache.fail = True

    assert await google_chat._service_account_access_token(service_account(), [SCOPE]) == "token-1"
    assert await google_chat._service_account_access_token(service_account(), [SCOPE]) == "token-2"

    assert fake_cache.store == {}


async def test_teams_token_is_stored_per_tenant_and_secret_under_a_hashed_key(
    fake_cache: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TEAMS_TENANT_ID", raising=False)
    wire = TeamsWire()
    wire.install(monkeypatch)
    config = channel_config("microsoft_teams")

    assert await teams._get_teams_access_token(config) == "token-1"
    assert await teams._get_teams_access_token(config) == "token-1"
    config.extra_config = {"tenant_id": "contoso"}
    assert await teams._get_teams_access_token(config) == "token-2"

    assert len(wire.logins) == 2
    assert sorted(fake_cache.store.values()) == ["token-1", "token-2"]
    assert set(fake_cache.expires.values()) == {3300}
    assert not any(part in key for key in fake_cache.store for part in ("bot-app", "access-token", "contoso"))


async def test_a_redis_outage_falls_open_to_a_direct_teams_mint(
    fake_cache: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = TeamsWire()
    wire.install(monkeypatch)
    fake_cache.fail = True

    assert await teams._get_teams_access_token(channel_config("microsoft_teams")) == "token-1"

    assert fake_cache.store == {}
