"""Offline checks: invalid transaction-pool routes must fail before connecting."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from psycopg.conninfo import conninfo_to_dict
from pydantic import ValidationError

from app.config import Settings
from app.db import pool
from app.db.connection import DbConnection


def test_pool_mode_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_POOL_MODE", raising=False)
    assert Settings.model_validate({"_env_file": None}).DATABASE_POOL_MODE == "direct"
    with pytest.raises(ValidationError, match="DATABASE_POOL_MODE"):
        Settings.model_validate({"DATABASE_POOL_MODE": "session"})


@pytest.mark.parametrize(
    ("main", "alias"),
    [
        ("postgresql://proxy/main", ""),
        ("postgresql://proxy/main", "  "),
        ("postgresql://proxy/%6dain", "main"),
        ("host=proxy dbname=main", " main "),
        ("postgresql://proxy", "durable"),
        ("host=proxy dbname='  '", "durable"),
        ("postgresql://proxy/main", "postgresql://elsewhere/other"),
        ("postgresql://proxy/main", "host=elsewhere dbname=other"),
        ("postgresql://proxy/main", "main\x00suffix"),
    ],
)
async def test_refuses_ineffective_or_unsafe_alias_before_opening(
    monkeypatch: pytest.MonkeyPatch, main: str, alias: str
) -> None:
    settings = Settings.model_validate(
        {"DATABASE_POOL_MODE": "transaction", "DATABASE_PGBOUNCER_DURABLE_DATABASE": alias}
    )
    monkeypatch.setattr(pool, "get_settings", lambda: settings)
    monkeypatch.setattr(pool, "AsyncConnectionPool", MagicMock(side_effect=AssertionError("unexpected connection")))
    with pytest.raises(ValueError, match="DATABASE_"):
        await pool.init_pool(conninfo=main)


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("db", "wrong_database"),
        ("role", "wrong_role"),
        ("source", "session"),
        ("lock_timeout", 10),
        ("statement_timeout", 30001),
        ("idle_in_transaction_session_timeout", 0),
    ],
)
async def test_bad_durable_server_closes_both_unpublished_pools(
    monkeypatch: pytest.MonkeyPatch, field: str, bad_value: str | int
) -> None:
    main = "postgresql://user:p%40ss@proxy:6432/app?sslmode=require"
    alias = "other'alias"
    settings = Settings.model_validate(
        {
            "DATABASE_POOL_MODE": "transaction",
            "DATABASE_PGBOUNCER_DURABLE_DATABASE": alias,
            "DATABASE_STATEMENT_TIMEOUT_MS": 30000,
            "DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS": 60000,
        }
    )
    created: list[MagicMock] = []
    checked: list[object] = []

    @asynccontextmanager
    async def checkout() -> AsyncGenerator[MagicMock]:
        raw = MagicMock()
        checked.append(raw)
        try:
            yield raw
        finally:
            checked.remove(raw)

    def build(**kwargs: object) -> MagicMock:
        instance = MagicMock()
        instance.conninfo = kwargs["conninfo"]
        instance.max_idle = kwargs["max_idle"]
        instance.max_lifetime = kwargs["max_lifetime"]
        instance.open = AsyncMock()
        instance.close = AsyncMock()
        instance.connection = checkout
        created.append(instance)
        return instance

    async def server_settings(db: DbConnection, query: str) -> list[dict[str, object]]:
        assert pool.pool_stats() == ()
        rows: list[dict[str, object]] = [
            {"db": "app", "role": "user", "name": name, "setting": value, "source": "database user"}
            for name, value in (
                ("statement_timeout", 30000),
                ("idle_in_transaction_session_timeout", 60000),
                ("lock_timeout", 0),
            )
        ]
        if db.raw is not checked[0]:
            for row in rows:
                if field == row["name"]:
                    row["setting"] = bad_value
                elif field in row:
                    row[field] = bad_value
        return rows

    monkeypatch.setattr(pool, "get_settings", lambda: settings)
    monkeypatch.setattr(pool, "AsyncConnectionPool", build)
    monkeypatch.setattr(DbConnection, "fetchall", server_settings)
    with pytest.raises(RuntimeError, match="PgBouncer"):
        await pool.init_pool(conninfo=main)
    assert checked == []
    assert pool.pool_stats() == ()
    request, durable = created
    assert conninfo_to_dict(request.conninfo) == conninfo_to_dict(main)
    assert conninfo_to_dict(durable.conninfo) == {**conninfo_to_dict(main), "dbname": alias}
    for instance in created:
        instance.close.assert_awaited_once()
