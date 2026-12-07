"""Fakes for the subscription renewal and single-flight refresh tests: Redis, a recording logger, a progress record."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import ModuleType
from uuid import UUID, uuid4

import pytest
from redis.exceptions import RedisError

from app.config import get_settings
from app.core.security import encrypt_data
from app.records.llm import LLMModelRecord, SubscriptionRenewalCandidate
from app.services import (
    chatgpt_oauth,
    chatgpt_subscription,
    grok_oauth,
    grok_subscription,
    subscription_refresh_lock,
    subscription_renewal,
)

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
TENANT = UUID(int=1)


def candidate(**changes: object) -> SubscriptionRenewalCandidate:
    """A Grok row that is due: it expires in 30 minutes and its token was persisted 5.5 hours before that."""
    row = SubscriptionRenewalCandidate(
        id=uuid4(),
        tenant_id=TENANT,
        label="Grok SuperGrok",
        auth_kind="grok_subscription",
        token_expires_at=NOW + timedelta(minutes=30),
        updated_at=NOW - timedelta(hours=5, minutes=30),
        has_refresh_token=True,
        access_marker="marker-1",
    )
    return replace(row, **changes)


STALE = datetime(2020, 1, 1, tzinfo=UTC)
FRESH = datetime(2999, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Kit:
    """What differs between the two providers."""

    module: ModuleType
    auth_kind: str

    def authorized(self, access: str) -> object:
        if self.module is grok_subscription:
            return grok_oauth.TokenPoll(
                status="authorized",
                tokens=grok_oauth.GrokOAuthTokens(access, "rotated", 3600, "Bearer", ""),
            )
        return chatgpt_oauth.TokenPoll(
            status="authorized",
            tokens=chatgpt_oauth.ChatGPTOAuthTokens(access, "rotated", 3600, "Bearer", "", "", "acct"),
        )

    def refused(self) -> object:
        if self.module is grok_subscription:
            return grok_oauth.TokenPoll(status="expired", error="expired", terminal=True)
        return chatgpt_oauth.TokenPoll(status="expired", error="expired", terminal=True)


GROK = Kit(grok_subscription, "grok_subscription")
CHATGPT = Kit(chatgpt_subscription, "chatgpt_subscription")
KITS = [pytest.param(GROK, id="grok"), pytest.param(CHATGPT, id="chatgpt")]


def stored_row(kit: Kit, *, refresh: str = "old-refresh") -> LLMModelRecord:
    return LLMModelRecord(
        id=uuid4(),
        provider="grok" if kit.module is grok_subscription else "openai",
        model="model",
        api_key_encrypted="enc-access",
        label="Subscription",
        tenant_id=TENANT,
        auth_kind=kit.auth_kind,
        refresh_token_encrypted=encrypt_data(refresh, get_settings().SECRET_KEY),
        token_expires_at=STALE,
        updated_at=STALE,
    )


class FakeRedis:
    """The Redis commands the refresh lock and the block flag use, with a switch that fails every command."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.options: dict[str, dict[str, int | None]] = {}
        self.commands: list[str] = []
        self.fail: Exception | None = None
        # A value another process writes the instant after a ``get`` finds the key missing.
        self.taken_after_miss: str | None = None

    def _run(self, command: str) -> None:
        self.commands.append(command)
        if self.fail is not None:
            raise self.fail

    async def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None, px: int | None = None
    ) -> bool | None:
        self._run("set")
        if nx and key in self.values:
            return None
        self.values[key] = value
        self.options[key] = {"ex": ex, "px": px}
        return True

    async def get(self, key: str) -> str | None:
        self._run("get")
        value = self.values.get(key)
        if value is None and self.taken_after_miss is not None:
            self.values[key] = self.taken_after_miss
        return value

    async def delete(self, key: str) -> int:
        self._run("delete")
        return int(self.values.pop(key, None) is not None)

    async def eval(self, script: str, numkeys: int, key: str, token: str) -> int:
        self._run("eval")
        if self.values.get(key) == token:
            del self.values[key]
            return 1
        return 0


@dataclass(slots=True)
class RecordingLogger:
    """Stands in for ``app.core.logging.logger``: every record as its level, formatted message and bound fields."""

    records: list[tuple[str, str, dict[str, object]]] = field(default_factory=list)

    def bind(self, **extra: object) -> BoundLogger:
        return BoundLogger(self, extra)

    def warning(self, message: str, *args: object) -> None:
        self.records.append(("warning", message.format(*args), {}))

    def info(self, message: str, *args: object) -> None:
        self.records.append(("info", message.format(*args), {}))

    def text(self) -> str:
        return "\n".join(f"{message} {extra}" for _level, message, extra in self.records)


@dataclass(frozen=True, slots=True)
class BoundLogger:
    root: RecordingLogger
    extra: dict[str, object]

    def warning(self, message: str, *args: object) -> None:
        self.root.records.append(("warning", message.format(*args), self.extra))


@dataclass(slots=True)
class RecordingProgress:
    """A loop's progress record that counts beats and how deep inside ``exempt()`` the code currently is."""

    beats: int = 0
    depth: int = 0

    def beat(self) -> None:
        self.beats += 1

    @contextmanager
    def exempt(self) -> Generator[None]:
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    """One Redis behind both the refresh lock and the renewal block flag."""
    fake = FakeRedis()

    async def get_redis() -> FakeRedis:
        return fake

    monkeypatch.setattr(subscription_refresh_lock, "get_redis", get_redis)
    monkeypatch.setattr(subscription_renewal, "get_redis", get_redis)
    return fake


@pytest.fixture
def unreachable_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pins a test that refreshes a login to no Redis: the lock fails open, whatever the environment has."""

    async def get_redis() -> FakeRedis:
        raise RedisError("unreachable")

    monkeypatch.setattr(subscription_refresh_lock, "get_redis", get_redis)
