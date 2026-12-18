"""The refresh attempts of a subscription row and the provider behind a refresh, as fakes (no network, no PostgreSQL).

``Database`` is ``llm_models`` with its refresh attempts as every replica sees them: the ``llm_model_dao`` calls a
refresh makes, with leases counted on the test's ``Clock`` so time moves only when a test says so. ``Provider`` is the
identity provider and ``FencedProvider`` adds the token write behind a refresh and the authority of its caller,
observed from inside the transaction. The SQL itself is proved against PostgreSQL in
``test_subscription_renewal_postgres``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, override
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.security import encrypt_data
from app.dao.llm_dao import llm_model_dao
from app.dao.user_dao import user_dao
from app.db import session
from app.db.connection import DbConnection
from app.records.identity import IdentityRecord
from app.records.llm import LLMModelRecord, RefreshClaim, RefreshFence, RefreshState
from app.records.user import UserRecord
from app.services.subscription_boundaries import end_subscription_refresh
from subscription_renewal_fakes import FRESH, KITS, Clock, Kit

if TYPE_CHECKING:
    from tests.transaction_pool_fakes import CountingPool

__all__ = [
    "AUTHORITY_CHANGES",
    "Attempt",
    "Database",
    "DuringCall",
    "FencedProvider",
    "Provider",
    "Write",
    "database",
    "kit",
    "provider",
]


# What can change under an admin while a refresh runs (see ``FencedProvider.revoke``).
AUTHORITY_CHANGES = ["identity", "membership", "role", "tenant", "password"]


@dataclass(slots=True)
class Attempt:
    token: UUID
    digest: str
    lease_until: float


class Database:
    """The rows and the attempt table, shared by every caller in the test as one database is shared by replicas."""

    def __init__(self, clock: Clock) -> None:
        self.clock: Clock = clock
        self.rows: dict[UUID, LLMModelRecord] = {}
        self.attempts: dict[UUID, Attempt] = {}

    def add(self, row: LLMModelRecord) -> LLMModelRecord:
        self.rows[row.id] = row
        return row

    @staticmethod
    def digest(row: LLMModelRecord) -> str:
        return f"{row.api_key_encrypted}|{row.refresh_token_encrypted}"

    @staticmethod
    def marker(row: LLMModelRecord) -> str:
        """The access-token marker a listing carries for ``row`` (the SQL hashes the stored access token)."""
        return f"access:{row.api_key_encrypted}"

    def peer_attempt(self, row: LLMModelRecord, *, lease: float) -> Attempt:
        """An attempt another replica made on the row's credential; it stays live ``lease`` seconds from now.

        A negative lease is an attempt whose owner is gone: nobody finished it and nobody ever will.
        """
        attempt = Attempt(uuid4(), self.digest(row), self.clock.now + lease)
        self.attempts[row.id] = attempt
        return attempt

    async def get(self, model_id: UUID) -> LLMModelRecord | None:
        return self.rows.get(model_id)

    async def access_marker(self, model_id: UUID) -> str | None:
        row = self.rows.get(model_id)
        return None if row is None else self.marker(row)

    async def get_metadata(self, model_id: UUID) -> LLMModelRecord | None:
        """The row without its credentials, as ``llm_model_dao.get_metadata`` reads it."""
        row = self.rows.get(model_id)
        return None if row is None else replace(row, api_key_encrypted="", refresh_token_encrypted=None)

    async def claim_refresh(self, model_id: UUID, lease: timedelta) -> RefreshClaim:
        held = self.attempts.get(model_id)
        digest = self.digest(self.rows[model_id])
        if held is None or held.digest != digest:
            token = uuid4()
            self.attempts[model_id] = Attempt(token, digest, self.clock.now + lease.total_seconds())
            return RefreshClaim(RefreshState.CLAIMED, RefreshFence(model_id, token))
        return RefreshClaim(RefreshState.LIVE if held.lease_until > self.clock.now else RefreshState.UNRESOLVED)

    async def refresh_in_flight(self, model_id: UUID) -> bool:
        held, row = self.attempts.get(model_id), self.rows.get(model_id)
        return (
            held is not None
            and row is not None
            and held.digest == self.digest(row)
            and held.lease_until > self.clock.now
        )

    async def end_refresh(self, fence: RefreshFence) -> bool:
        held = self.attempts.get(fence.model_id)
        if held is None or held.token != fence.token:
            return False
        del self.attempts[fence.model_id]
        return True

    async def supersede_refresh(self, model_id: UUID) -> None:
        _ = self.attempts.pop(model_id, None)

    async def abandon_refresh(self, fence: RefreshFence) -> None:
        held = self.attempts.get(fence.model_id)
        if held is not None and held.token == fence.token:
            held.lease_until = self.clock.now

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in (
            "get",
            "get_metadata",
            "access_marker",
            "claim_refresh",
            "refresh_in_flight",
            "end_refresh",
            "supersede_refresh",
            "abandon_refresh",
        ):
            monkeypatch.setattr(llm_model_dao, name, getattr(self, name))


@dataclass(frozen=True, slots=True)
class DuringCall:
    """The database as the provider call finds it: pool checkouts held, a transaction open, attempts, commits so far."""

    checkouts: int
    transaction: bool
    attempts: int
    commits: int


@dataclass(frozen=True, slots=True)
class Write:
    """One token write: the row it rewrites, the claim it settles and whether it runs inside a transaction."""

    existing: LLMModelRecord | None
    fence: RefreshFence | None
    transaction: bool


class Provider:
    """The identity provider: every refresh token presented to it, a gate that holds the call open, what it answers."""

    def __init__(self, kit: Kit) -> None:
        self.kit: Kit = kit
        self.presented: list[str] = []
        self.gate: asyncio.Event | None = None
        self.entered: asyncio.Event = asyncio.Event()
        self.refuse: bool = False
        self.failures: list[Exception] = []

    def observe(self) -> None:
        """What a subclass records at the moment a call arrives."""

    async def refresh_access_token(self, refresh_token: str) -> object:
        self.presented.append(refresh_token)
        self.observe()
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.failures:
            raise self.failures.pop(0)
        return self.kit.refused() if self.refuse else self.kit.authorized("fresh-access")

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(self.kit.module, "refresh_access_token", self.refresh_access_token)


class FencedProvider(Provider):
    """The provider and the token write behind one refresh on the fake ``Database``, with the caller's authority."""

    def __init__(self, kit: Kit, database: Database, pool: CountingPool, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(kit)
        self.database: Database = database
        self.pool: CountingPool = pool
        self.monkeypatch: pytest.MonkeyPatch = monkeypatch
        self.persist_error: Exception | None = None
        self.during_call: list[DuringCall] = []
        self.writes: list[Write] = []
        self.signed_in: UserRecord | None = None
        self.install(monkeypatch)

    def admin_for(self, row: LLMModelRecord) -> UserRecord:
        """An org admin of the row's company, signed in: every authority recheck finds them until ``change_authority``."""
        identity = IdentityRecord(id=uuid4())
        admin = UserRecord(
            id=uuid4(), tenant_id=row.tenant_id, role=UserRole.ORG_ADMIN, identity_id=identity.id, identity=identity
        )
        self.signed_in = admin
        self.monkeypatch.setattr(user_dao, "get_with_identity", self._load)
        return admin

    def change_authority(self, **changes: object) -> None:
        """What the next authority recheck of the signed-in admin finds, for instance ``is_active=False``."""
        assert self.signed_in is not None
        self.signed_in = replace(self.signed_in, **changes)

    def revoke(self, how: str) -> None:
        """Take away what the signed-in admin's next authority recheck needs; ``how`` is one of ``AUTHORITY_CHANGES``."""
        assert self.signed_in is not None
        identity = self.signed_in.identity
        assert identity is not None
        match how:
            case "identity":
                self.change_authority(identity=replace(identity, is_active=False))
            case "membership":
                self.change_authority(tenant_id=uuid4())
            case "role":
                self.change_authority(role="member")
            case "password":
                self.change_authority(identity=replace(identity, must_change_password=True))
            case "tenant":
                self.monkeypatch.setattr(DbConnection, "fetchone", AsyncMock(return_value={"is_active": False}))
            case _:
                raise AssertionError(how)

    async def _load(self, _user_id: UUID, *, fresh: bool = False) -> UserRecord:
        assert self.signed_in is not None
        return self.signed_in

    @override
    def observe(self) -> None:
        self.during_call.append(
            DuringCall(
                checkouts=self.pool.active,
                transaction=session.get_connection() is not None,
                attempts=len(self.database.attempts),
                commits=self.pool.raw.commits,
            )
        )

    async def persist(
        self,
        tenant_id: UUID,
        tokens: object,
        *,
        existing: LLMModelRecord | None = None,
        fence: RefreshFence | None = None,
    ) -> LLMModelRecord:
        self.writes.append(Write(existing, fence, session.get_connection() is not None))
        if self.persist_error is not None:
            raise self.persist_error
        assert existing is not None
        await end_subscription_refresh(existing.id, fence)
        saved = replace(
            existing,
            api_key_encrypted=encrypt_data("fresh-access", get_settings().SECRET_KEY),
            token_expires_at=FRESH,
            updated_at=FRESH,
        )
        self.database.rows[saved.id] = saved
        return saved

    @override
    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().install(monkeypatch)
        monkeypatch.setattr(self.kit.module, "persist_subscription_tokens", self.persist)


@pytest.fixture(params=KITS)
def kit(request: pytest.FixtureRequest) -> Kit:
    assert isinstance(request.param, Kit)
    return request.param


@pytest.fixture
def database(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> Database:
    fake = Database(clock)
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def provider(kit: Kit, database: Database, owned_pool: CountingPool, monkeypatch: pytest.MonkeyPatch) -> FencedProvider:
    return FencedProvider(kit, database, owned_pool, monkeypatch)
