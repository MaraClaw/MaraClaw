"""Doubles for the revocation generations: pinned SQL reads and a recorder for UserDAO statements."""

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Self
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.dao.identity_dao import identity_dao
from app.dao.projection_contracts import UserGenerationsProjection
from app.dao.user_dao import _IDENTITY_COLUMNS, _USER_COLUMNS, FreshPrincipal, user_dao
from app.db import session as session_module
from app.records.user import UserRecord


async def pinned_generations(user_id: UUID, identity_id: UUID) -> UserGenerationsProjection | None:
    """Both counters as one statement answers them, from the pins and ``identity_dao.get_auth_generation``."""
    auth_generation = await identity_dao.get_auth_generation(identity_id)
    membership_generation = await user_dao.get_membership_generation(user_id)
    if auth_generation is None or membership_generation is None:
        return None
    return {"auth_generation": auth_generation, "membership_generation": membership_generation}


async def pinned_bearer_principal(user_id: UUID, *, fresh: bool) -> FreshPrincipal | None:
    """The user ``user_dao.get_with_identity`` answers, beside both counters from the pins."""
    user = await (user_dao.get_with_identity(user_id, fresh=True) if fresh else user_dao.get_with_identity(user_id))
    if user is None:
        return None
    return FreshPrincipal(
        user, None if user.identity_id is None else await pinned_generations(user.id, user.identity_id)
    )


async def pinned_mint_generations(user_id: UUID, identity_id: UUID | None = None) -> UserGenerationsProjection | None:
    """Both counters of a new token, each pin awaited once; a known identity without a membership counts from 0."""
    subject = identity_id
    if subject is None:
        user = await user_dao.get(user_id)
        subject = None if user is None else user.identity_id
    if subject is None:
        return None
    auth_generation = await identity_dao.get_auth_generation(subject)
    membership_generation = await user_dao.get_membership_generation(user_id)
    if membership_generation is None and identity_id is not None:
        membership_generation = 0
    if auth_generation is None or membership_generation is None:
        return None
    return {"auth_generation": auth_generation, "membership_generation": membership_generation}


def pin_membership_generation(monkeypatch: pytest.MonkeyPatch, value: int | None = 0) -> AsyncMock:
    """Make the membership read return ``value`` (0 matches tokens minted by the same fixture).

    The one-statement reads (the generation check, the bearer's principal and the mint) answer from this pin and from
    whatever ``identity_dao.get_auth_generation`` returns when they run, so a test pins the two counters the way it
    always has. ``get_fresh_principal`` is left alone: the chat suites pin it themselves.
    """
    read = AsyncMock(return_value=value)
    monkeypatch.setattr(user_dao, "get_membership_generation", read)
    monkeypatch.setattr(user_dao, "get_generations", pinned_generations)
    monkeypatch.setattr(user_dao, "get_bearer_principal", pinned_bearer_principal)
    monkeypatch.setattr(user_dao, "get_mint_generations", pinned_mint_generations)
    return read


class _Cursor:
    def __init__(self, parent: RecordingUserConnection) -> None:
        self._parent = parent

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self._parent.executed.append((query, params or {}))

    async def executemany(self, query: str, params_seq: Sequence[Any]) -> None:
        for params in params_seq:
            await self.execute(query, params)

    async def fetchone(self) -> dict[str, object]:
        query, params = self._parent.executed[-1]
        user = self._parent.user
        if "FROM tenants" in query:
            return {"id": params["id"]}
        if query.startswith("SELECT membership_generation"):
            return {"membership_generation": self._parent.generation}
        if query.startswith("SELECT i.auth_generation, "):
            return {"auth_generation": self._parent.auth_generation, "membership_generation": self._parent.generation}
        if "AS i_auth_generation" in query:
            return self._principal_row()
        if query.startswith("SELECT tenant_id FROM users"):
            return {"tenant_id": user.tenant_id}
        is_active = user.is_active
        if query.startswith("UPDATE users"):
            is_active = bool(params["is_active"]) if "is_active" in params else "SET is_active = FALSE" not in query
        return {
            "id": user.id,
            "identity_id": user.identity_id,
            "tenant_id": user.tenant_id,
            "display_name": user.display_name,
            "role": str(user.role),
            "is_active": is_active,
            "registration_source": "web",
        }

    def _principal_row(self) -> dict[str, object]:
        user, identity = self._parent.user, self._parent.user.identity
        row: dict[str, object] = {column: getattr(user, column) for column in _USER_COLUMNS}
        row.update({f"i_{column}": getattr(identity, column, None) for column in _IDENTITY_COLUMNS})
        row.update(i_auth_generation=self._parent.auth_generation, u_membership_generation=self._parent.generation)
        return row

    async def fetchall(self) -> list[dict[str, object]]:
        query, _params = self._parent.executed[-1]
        return [{"id": self._parent.user.id}] if query.startswith("UPDATE users") else []


class RecordingUserConnection:
    """Raw psycopg connection double: records every statement and answers user reads with one membership row."""

    def __init__(self, user: UserRecord) -> None:
        self.user = user
        self.generation = 0
        self.auth_generation = 0
        self.executed: list[tuple[str, Mapping[str, object]]] = []

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    async def set_autocommit(self, value: bool) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    def connection(self) -> RecordingUserConnection:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    def updates_to(self, table: str) -> list[tuple[str, Mapping[str, object]]]:
        return [(query, params) for query, params in self.executed if query.lstrip().startswith(f"UPDATE {table} ")]


@contextmanager
def recording_user_writes(monkeypatch: pytest.MonkeyPatch, user: UserRecord) -> Generator[RecordingUserConnection]:
    """Route the pool to a recorder for the duration of the block."""
    raw = RecordingUserConnection(user)
    monkeypatch.setattr(session_module, "get_pool", lambda: raw)
    token = session_module._conn_ctx.set(None)
    try:
        yield raw
    finally:
        session_module._conn_ctx.reset(token)
