"""Add/remove and ring picker for stored Tavily API keys."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.core.security import encrypt_data
from app.dao.tavily_api_key import TavilyApiKeyRecord
from app.db.errors import UniqueViolationError
from app.services.tavily.errors import is_quota_error
from app.services.tavily.keys import (
    DuplicateTavilyKeyError,
    DuplicateTavilyKeyLabelError,
    TavilyKeyNotFoundError,
    add_key,
    advance_cursor,
    current_key,
    fingerprint_api_key,
    list_keys,
    public_key_view,
    remove_key,
    should_use_tavily_proxy,
)


class MemoryKeyDao:
    def __init__(self) -> None:
        self.rows: dict[UUID, TavilyApiKeyRecord] = {}
        self.cursor: UUID | None = None

    async def get(self, key_id: UUID) -> TavilyApiKeyRecord | None:
        return self.rows.get(key_id)

    async def get_by_fingerprint(self, fingerprint: str) -> TavilyApiKeyRecord | None:
        for row in self.rows.values():
            if row.key_fingerprint == fingerprint:
                return row
        return None

    async def get_by_label(self, label: str) -> TavilyApiKeyRecord | None:
        for row in self.rows.values():
            if row.label.lower() == label.lower():
                return row
        return None

    async def max_position(self) -> int | None:
        if not self.rows:
            return None
        return max(row.position for row in self.rows.values())

    async def list_ordered(self) -> list[TavilyApiKeyRecord]:
        return sorted(self.rows.values(), key=lambda row: (row.position, str(row.id)))

    async def list_active_ordered(self, *, now: datetime) -> list[TavilyApiKeyRecord]:
        active = [
            row
            for row in self.rows.values()
            if row.status == "active" and (row.exhausted_until is None or row.exhausted_until <= now)
        ]
        return sorted(active, key=lambda row: (row.position, str(row.id)))

    async def create(self, *, obj_in: dict[str, Any]) -> TavilyApiKeyRecord:
        record = TavilyApiKeyRecord(
            id=uuid4(),
            label=str(obj_in["label"]),
            key_ciphertext=str(obj_in["key_ciphertext"]),
            key_fingerprint=str(obj_in["key_fingerprint"]),
            position=int(obj_in["position"]),
            status=str(obj_in.get("status") or "active"),
        )
        self.rows[record.id] = record
        return record

    async def update(self, *, db_obj: TavilyApiKeyRecord, obj_in: dict[str, Any]) -> TavilyApiKeyRecord:
        for key, value in obj_in.items():
            setattr(db_obj, key, value)
        return db_obj

    async def delete(self, *, record_id: UUID) -> TavilyApiKeyRecord | None:
        return self.rows.pop(record_id, None)

    async def get_cursor_key_id(self) -> UUID | None:
        return self.cursor

    async def set_cursor_key_id(self, key_id: UUID | None) -> None:
        self.cursor = key_id


@pytest.fixture
def key_dao(monkeypatch: pytest.MonkeyPatch) -> MemoryKeyDao:
    from app.services.tavily import keys as keys_mod

    store = MemoryKeyDao()
    monkeypatch.setattr(keys_mod, "tavily_api_key_dao", store)
    monkeypatch.setattr(keys_mod, "get_settings", lambda: SimpleNamespace(SECRET_KEY="test-secret", TAVILY_API_KEY=""))
    return store


@pytest.mark.asyncio
async def test_add_two_keys_and_remove_current_moves_cursor(key_dao: MemoryKeyDao) -> None:
    first = await add_key(label="one", api_key="lk-one")
    second = await add_key(label="two", api_key="lk-two")
    assert first.position == 0
    assert second.position == 1
    assert key_dao.cursor == first.id
    assert [row.label for row in await list_keys()] == ["one", "two"]

    await remove_key(first.id)
    assert key_dao.cursor == second.id
    assert [row.label for row in await list_keys()] == ["two"]


@pytest.mark.asyncio
async def test_remove_last_key_clears_cursor(key_dao: MemoryKeyDao) -> None:
    only = await add_key(label="only", api_key="lk-only")
    await remove_key(only.id)
    assert key_dao.cursor is None
    assert await list_keys() == []
    assert await current_key() is None


@pytest.mark.asyncio
async def test_add_rejects_blank_label(key_dao: MemoryKeyDao) -> None:
    _ = key_dao
    with pytest.raises(ValueError, match="label is required"):
        await add_key(label="   ", api_key="lk-secret")


@pytest.mark.asyncio
async def test_add_duplicate_fingerprint_raises(key_dao: MemoryKeyDao) -> None:
    _ = await add_key(label="a", api_key="same-secret")
    with pytest.raises(DuplicateTavilyKeyError):
        _ = await add_key(label="b", api_key="same-secret")


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Prod", "PROD", "prod", "  pRoD  "])
async def test_add_duplicate_label_raises_and_stores_nothing(key_dao: MemoryKeyDao, label: str) -> None:
    first = await add_key(label="Prod", api_key="lk-one")
    with pytest.raises(DuplicateTavilyKeyLabelError):
        _ = await add_key(label=label, api_key="lk-two")
    assert list(key_dao.rows) == [first.id]
    assert key_dao.cursor == first.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("constraint", "expected"),
    [
        ("ux_tavily_api_keys_label", DuplicateTavilyKeyLabelError),
        ("uq_tavily_api_keys_fingerprint", DuplicateTavilyKeyError),
    ],
)
async def test_add_race_maps_the_violated_constraint(
    key_dao: MemoryKeyDao, monkeypatch: pytest.MonkeyPatch, constraint: str, expected: type[Exception]
) -> None:
    async def lose_the_race(*, obj_in: dict[str, Any]) -> TavilyApiKeyRecord:
        del obj_in
        raise UniqueViolationError(constraint=constraint)

    monkeypatch.setattr(key_dao, "create", lose_the_race)
    with pytest.raises(expected):
        _ = await add_key(label="a", api_key="lk-one")
    assert key_dao.rows == {}


@pytest.mark.asyncio
async def test_remove_missing_key_raises(key_dao: MemoryKeyDao) -> None:
    with pytest.raises(TavilyKeyNotFoundError):
        await remove_key(uuid4())


@pytest.mark.asyncio
async def test_picker_cycles_three_keys_and_wraps(key_dao: MemoryKeyDao) -> None:
    a = await add_key(label="a", api_key="ka")
    b = await add_key(label="b", api_key="kb")
    c = await add_key(label="c", api_key="kc")
    current = await current_key()
    assert current is not None
    assert current.id == a.id
    nxt = await advance_cursor(a.id)
    assert nxt is not None
    assert nxt.id == b.id
    nxt = await advance_cursor(b.id)
    assert nxt is not None
    assert nxt.id == c.id
    nxt = await advance_cursor(c.id)
    assert nxt is not None
    assert nxt.id == a.id


@pytest.mark.asyncio
async def test_picker_skips_exhausted_and_disabled(key_dao: MemoryKeyDao) -> None:
    a = await add_key(label="a", api_key="ka")
    b = await add_key(label="b", api_key="kb")
    c = await add_key(label="c", api_key="kc")
    b.status = "disabled"
    a.exhausted_until = datetime.now(UTC) + timedelta(hours=1)
    current = await current_key()
    assert current is not None
    assert current.id == c.id


@pytest.mark.asyncio
async def test_public_view_hides_ciphertext(key_dao: MemoryKeyDao) -> None:
    record = await add_key(label="shown", api_key="super-secret-key")
    view = public_key_view(record)
    assert "key_ciphertext" not in view
    assert view["fingerprint"] == fingerprint_api_key("super-secret-key")
    assert encrypt_data("super-secret-key", "test-secret") not in str(view)


def test_quota_classifier_distinguishes_quota_from_other_failures() -> None:
    assert is_quota_error(432) is True
    assert is_quota_error(433) is True
    assert is_quota_error(429) is False
    assert is_quota_error(434) is False
    assert is_quota_error(401) is False
    assert is_quota_error(503) is False


@pytest.mark.parametrize(("enabled", "has_key"), [(True, True), (True, False), (False, True)])
async def test_proxy_eligibility_uses_key_ring_when_base_is_derived(
    key_dao: MemoryKeyDao, monkeypatch: pytest.MonkeyPatch, enabled: bool, has_key: bool
) -> None:
    from app.services.tavily import keys as keys_mod

    settings = keys_mod.get_settings()
    monkeypatch.setattr(settings, "TAVILY_PROXY_ENABLED", enabled, raising=False)
    monkeypatch.setattr(settings, "TAVILY_PROXY_BASE_URL", "", raising=False)
    monkeypatch.setattr(keys_mod, "get_settings", lambda: settings)
    if has_key:
        await add_key(label="stored", api_key="ring-only-key")

    eligible = await should_use_tavily_proxy()

    assert eligible is (enabled and has_key)
